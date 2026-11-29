"""Restore pinned FastEmbed data into the project's persistent model cache.

Run with the app's Python. --check verifies all files without network access.
No corpus/index writes, model-code execution, or paid LLM requests are made.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path, PurePosixPath
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

# Revisions recovered from the application's original FastEmbed snapshots.
# Digests are immutable Hugging Face Git blob IDs, or LFS SHA-256 for ONNX.
MODELS = (
    {
        "model": "BAAI/bge-small-zh-v1.5",
        "repository": "Qdrant/bge-small-zh-v1.5",
        "revision": "46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59",
        "files": {
            "config.json": (739, "60938626ad1097a0c1a14be4f8340e32c714a056"),
            "model_optimized.onnx": (94781076, "1294ea4b6331115a353d81f96b85e8c8d7fdcc284453d5b2fab5b016230aad38"),
            "ort_config.json": (1234, "31d3edac186bcfc7fb617662b7e0f750c7fef47a"),
            "special_tokens_map.json": (125, "a8b3208c2884c4efb86e49300fdd3dc877220cdf"),
            "tokenizer.json": (439125, "cdb3043fc938fc918c06e66cf704c2ba58f88747"),
            "tokenizer_config.json": (367, "3a59388f0fd1bd22dec2ce7902c1be8e1fb84107"),
            "vocab.txt": (109540, "ca4f9781030019ab9b253c6dcb8c7878b6dc87a5"),
        },
    },
    {
        "model": "Qdrant/bm25",
        "repository": "Qdrant/bm25",
        "revision": "22b8d2af71a76161e18dd432d2cee0eefa66e412",
        "files": {
            "config.json": (2, "9e26dfeeb6e641a33dae4961196235bdb965b21b"),
            "arabic.txt": (6348, "ee3a26e793f8ab69a44b30332708cc122b258b51"),
            "danish.txt": (424, "d3edc6757912e3d83acfa241859c4a1bdb6005ad"),
            "dutch.txt": (453, "cafa0324b53763f7efadda5b0f3d0321ffa7ab38"),
            "english.txt": (936, "1280aa3b08d64b846272b2d23314377200db36e9"),
            "finnish.txt": (1579, "47ee200f6781ddfdb31af37e317e1f05d10a04ff"),
            "french.txt": (813, "00af58791541ed63f33c98207199f6b32727f571"),
            "german.txt": (1362, "c2241d0ee7bbc192abe3b56efffb75f29a29e185"),
            "greek.txt": (2167, "9d08b144659c4ae804bb84a624e1248bb2b90e40"),
            "hungarian.txt": (1227, "94e9f9a0b07a68aeff30605fc445db71f63be630"),
            "italian.txt": (1654, "6ee02b51fb1711625c1de28595615cdecba4de7c"),
            "norwegian.txt": (851, "9ac1abbb6cba1fb3159caa6d88b25543b9080031"),
            "portuguese.txt": (1286, "eb53a8fc2544b16d2a849d98e26c6e34bf07bdb0"),
            "romanian.txt": (1910, "45651c90ec7ea5b26c51ea9a11fddafb00652190"),
            "russian.txt": (1235, "ecb83d4a7f393b67b054b44e337d683b2ff2d973"),
            "spanish.txt": (2176, "6a7d50cc633609c8bc2da53c3dac9a015c248b62"),
            "swedish.txt": (559, "742bb6263b99fb2ea6e1e3624a65eb2799a1e24c"),
            "turkish.txt": (260, "5a48ccce0737bb38cb99cafa1f8d3d0ce34e7488"),
        },
    },
)


def digest_file(path: Path, size: int, digest: str) -> bool:
    if not path.is_file() or path.stat().st_size != size:
        return False
    if len(digest) == 64:
        hasher = hashlib.sha256()
    elif len(digest) == 40:
        hasher = hashlib.sha1()
        hasher.update(f"blob {size}\0".encode("ascii"))
    else:
        raise ValueError("Invalid pinned file digest")
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            hasher.update(block)
    return hasher.hexdigest() == digest


def model_paths(cache: Path, model: dict) -> tuple[Path, Path, Path]:
    base = cache / ("models--" + model["repository"].replace("/", "--"))
    snapshot = base / "snapshots" / model["revision"]
    if not snapshot.resolve().is_relative_to(cache.resolve()):
        raise ValueError("Model snapshot escaped cache")
    return base, snapshot, base / "refs/main"


def install_model(cache: Path, model: dict, check: bool) -> dict:
    _, snapshot, reference = model_paths(cache, model)
    for name, (size, digest) in model["files"].items():
        relative = PurePosixPath(name)
        if relative.is_absolute() or ".." in relative.parts or "\\" in name:
            raise ValueError("Invalid pinned file path")
        target = snapshot / name
        if target.exists() and not digest_file(target, size, digest):
            raise ValueError(f"Existing model file differs from pinned version; not overwriting: {target}")
    if not check:
        from huggingface_hub import snapshot_download

        snapshot_download(repo_id=model["repository"], revision=model["revision"],
                          cache_dir=str(cache), allow_patterns=list(model["files"]),
                          token=False, max_workers=4)
    files = []
    for name, (size, digest) in model["files"].items():
        if not digest_file(snapshot / name, size, digest):
            raise ValueError(f"Missing or invalid model file: {snapshot / name}")
        files.append({"name": name, "size": size,
                      "algorithm": "sha256" if len(digest) == 64 else "git_blob_sha1", "digest": digest})
    if reference.is_file() and reference.read_text(encoding="utf-8").strip() != model["revision"]:
        raise ValueError(f"Existing model reference differs; not overwriting: {reference}")
    if check:
        if not reference.is_file():
            raise ValueError(f"Missing offline model reference: {reference}")
    else:
        reference.parent.mkdir(parents=True, exist_ok=True)
        reference.write_text(model["revision"], encoding="utf-8")
    print(f"Verified {model['model']} @ {model['revision']} ({len(files)} files)", flush=True)
    return {"model": model["model"], "repository": model["repository"],
            "revision": model["revision"], "files": files}


def setup(cache: Path, check: bool = False) -> dict:
    cache = cache.resolve()
    if not check:
        cache.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=2) as pool:
        models = list(pool.map(lambda model: install_model(cache, model, check), MODELS))
    report = {"cache_dir": str(cache), "models": models, "paid_api_calls": 0, "check_only": check}
    if not check:
        (cache / "amadeus_retrieval_manifest.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--check", action="store_true", help="Verify only; never access the network.")
    args = parser.parse_args()
    from amadeus.config import load_settings

    settings = load_settings()
    cache = args.cache_dir or settings.path(settings.fastembed_cache_dir)
    result = setup(cache, args.check)
    print(json.dumps({"cache_dir": result["cache_dir"], "models": len(result["models"]),
                      "check_only": args.check, "paid_api_calls": 0}, ensure_ascii=False))


if __name__ == "__main__":
    main()
