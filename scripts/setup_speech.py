"""Install isolated speech dependencies and download pinned, data-only model files.

Run with the app's working Python (3.12 on this workstation). This reuses that
interpreter's CUDA torch via system-site-packages, without changing its packages.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.request
import venv

ROOT = Path(__file__).resolve().parents[1]
TTS_REPO = "Loke-60000/christina-TTS"
TTS_REVISION = "e370ab6e7d2c0fbf282aa4904b0f82d3745e4552"
TTS15_REPO = "Loke-60000/christina-TTS-1.5"
TTS15_REVISION = "dec959661e3f30d2febffeea816e4d8c9db72c1a"
ASR_REPO = "Systran/faster-whisper-small"
ASR_REVISION = "536b0662742c02347bc0e980a01041f333bce120"
FASTER_QWEN_VERSION = "0.3.2"
FASTER_QWEN_REVISION = "a70afc0f81f7f5f8801c3227968f1102f43f211c"
FASTER_QWEN_SHA256 = "b17b2839d56cb178f5c382d85214ae62852b5728830bfeda066e6a15c832a364"
FASTER_QWEN_WHEEL = (
    "https://files.pythonhosted.org/packages/ea/c7/"
    "49525c63af1644d6706d415c61558c8013c675fbd5ef50bc5e4b7c2641dc/"
    "faster_qwen3_tts-0.3.2-py3-none-any.whl"
)
# The 1.5 checkpoint is the multilingual voice (7 speakers); the 1.0 checkpoint
# is kept as the Japanese/English fallback and for A/B listening.
TTS_MODELS = (
    (TTS15_REPO, TTS15_REVISION, "models/speech/christina-1.5"),
    (TTS_REPO, TTS_REVISION, "models/speech/christina-jp"),
)
ASR_MODEL = (ASR_REPO, ASR_REVISION, "models/speech/whisper-small")


def fetch_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=60) as response:
        return json.load(response)


def download_model(repo: str, revision: str, destination: Path) -> None:
    info = fetch_json(f"https://huggingface.co/api/models/{repo}/revision/{revision}?blobs=true")
    if info["sha"] != revision:
        raise RuntimeError("model_revision_mismatch")
    selected = [
        entry for entry in info["siblings"]
        if entry["rfilename"].endswith((".json", ".txt", ".safetensors"))
        or entry["rfilename"] == "README.md"
        or (repo == ASR_REPO and entry["rfilename"] == "model.bin")
    ]
    total = sum(entry.get("size", 0) for entry in selected)
    if total > 3_000_000_000:
        raise RuntimeError("download_exceeds_model_limit")
    destination.mkdir(parents=True, exist_ok=True)
    print(f"Downloading {repo}@{revision}: {total / 1_000_000:.1f} MB", flush=True)
    for entry in selected:
        name = entry["rfilename"]
        target = (destination / name).resolve()
        if not target.is_relative_to(destination.resolve()):
            raise RuntimeError("invalid_model_path")
        size = entry["size"]
        if target.is_file():
            if target.stat().st_size != size:
                raise RuntimeError(f"existing_model_file_size_mismatch: {name}")
            if not verified_file(target, entry):
                raise RuntimeError(f"existing_model_file_hash_mismatch: {name}")
            print(f"  verified {name}", flush=True)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".partial")
        if partial.is_file() and partial.stat().st_size == size and verified_file(partial, entry):
            partial.replace(target)
            print(f"  verified completed partial {name}", flush=True)
            continue
        url = f"https://huggingface.co/{repo}/resolve/{revision}/{name}"
        for attempt in range(4):
            try:
                offset = partial.stat().st_size if partial.exists() else 0
                request = urllib.request.Request(url, headers={"Range": f"bytes={offset}-"} if offset else {})
                with urllib.request.urlopen(request, timeout=90) as response:
                    if offset and response.status != 206:
                        offset = 0
                    with partial.open("ab" if offset else "wb") as output:
                        downloaded = offset
                        reported = time.monotonic()
                        while block := response.read(1024 * 1024):
                            downloaded += len(block)
                            if downloaded > size:
                                raise RuntimeError("download_size_exceeded")
                            output.write(block)
                            if time.monotonic() - reported > 15:
                                print(f"  {name}: {downloaded / size:.0%}", flush=True)
                                reported = time.monotonic()
                if partial.stat().st_size != size or not verified_file(partial, entry):
                    raise RuntimeError("download_integrity_failed")
                partial.replace(target)
                print(f"  downloaded {name}", flush=True)
                break
            except Exception as exc:
                if attempt == 3:
                    raise
                print(f"  retry {name}: {type(exc).__name__}", flush=True)
                time.sleep(2)
    manifest = {"repository": repo, "revision": revision, "bytes": total, "files": selected}
    (destination / "amadeus_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def sha256(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as source:
        while block := source.read(4 * 1024 * 1024):
            result.update(block)
    return result.hexdigest()


def verified_file(path: Path, entry: dict) -> bool:
    """LFS payloads use SHA-256; small files use the pinned Git blob digest."""
    if path.stat().st_size != entry["size"]:
        return False
    if digest := entry.get("lfs", {}).get("sha256"):
        return sha256(path) == digest
    blob_digest = hashlib.sha1(f"blob {entry['size']}\0".encode("ascii"))
    with path.open("rb") as source:
        while block := source.read(1024 * 1024):
            blob_digest.update(block)
    return blob_digest.hexdigest() == entry.get("blobId")


def install_dependencies(speech_env: Path, *, asr_only: bool = False) -> None:
    python = speech_env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    if not python.is_file():
        venv.EnvBuilder(with_pip=True, system_site_packages=True).create(speech_env)
    if asr_only:
        subprocess.run([str(python), "-m", "pip", "install", "--disable-pip-version-check",
                        "faster-whisper==1.2.1"], check=True)
        subprocess.run([str(python), "-c", "from faster_whisper import WhisperModel"], check=True)
        (speech_env / "amadeus_asr_ready.json").write_text(
            json.dumps({"faster_whisper": "1.2.1"}), encoding="utf-8")
        print("ASR dependencies verified.", flush=True)
        return
    subprocess.run([
        str(python), "-m", "pip", "install", "--disable-pip-version-check",
        "qwen-tts==0.1.1", "faster-whisper==1.2.1",
    ], check=True)
    # 0.4 switches to Transformers 5 / qwen-tts-hf. Keep this runtime on the
    # compatible 0.3.2 wheel; neither replace CUDA Torch nor resolve newer deps.
    subprocess.run([
        str(python), "-m", "pip", "install", "--disable-pip-version-check", "--no-deps",
        FASTER_QWEN_WHEEL + "#sha256=" + FASTER_QWEN_SHA256,
    ], check=True)
    probe = subprocess.run([
        str(python), "-c",
        "import json; from importlib.metadata import version; "
        "import qwen_tts, faster_whisper, faster_qwen3_tts, torch; "
        "print(json.dumps({name: version(name) for name in "
        "['qwen-tts', 'faster-whisper', 'faster-qwen3-tts', 'torch', 'transformers']}))",
    ], check=True, capture_output=True, text=True)
    versions = json.loads(probe.stdout.strip().splitlines()[-1])
    if (
        versions.get("qwen-tts") != "0.1.1"
        or versions.get("faster-whisper") != "1.2.1"
        or versions.get("faster-qwen3-tts") != FASTER_QWEN_VERSION
        or not versions.get("transformers", "").startswith("4.")
    ):
        raise RuntimeError("speech_dependency_version_mismatch")
    manifest = {
        "qwen_tts": versions["qwen-tts"], "faster_whisper": versions["faster-whisper"],
        "faster_qwen3_tts": versions["faster-qwen3-tts"], "torch": versions["torch"],
        "transformers": versions["transformers"],
        "accelerator": {
            "repository": "https://github.com/andimarafioti/faster-qwen3-tts",
            "revision": FASTER_QWEN_REVISION, "license": "MIT",
            "wheel_url": FASTER_QWEN_WHEEL, "wheel_sha256": FASTER_QWEN_SHA256,
        },
    }
    (speech_env / "amadeus_speech_ready.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print("Speech dependencies verified, including faster-qwen3-tts 0.3.2.", flush=True)


def download_models(models: tuple[tuple[str, str, str], ...] | None = None) -> None:
    for repo, revision, destination in models or (*TTS_MODELS, ASR_MODEL):
        download_model(repo, revision, ROOT / destination)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--models-only", action="store_true")
    scope.add_argument("--dependencies-only", action="store_true")
    features = parser.add_mutually_exclusive_group()
    features.add_argument("--tts-only", action="store_true",
                          help="Download only the TTS voice checkpoints (both versions), not ASR.")
    features.add_argument("--asr-only", action="store_true",
                          help="Install CPU speech recognition without Torch or TTS checkpoints.")
    args = parser.parse_args()
    speech_env = ROOT / ".venv-speech"
    if not args.models_only:
        install_dependencies(speech_env, asr_only=args.asr_only)
    if not args.dependencies_only:
        selected = (ASR_MODEL,) if args.asr_only else TTS_MODELS if args.tts_only else (*TTS_MODELS, ASR_MODEL)
        download_models(selected)
    print("Speech setup complete.", flush=True)


if __name__ == "__main__":
    main()
