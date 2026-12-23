"""仅在显式运行 make models 时下载固定版本模型。"""

import platform
from pathlib import Path

from huggingface_hub import snapshot_download

from refund_guard.retrieval.semantic import MODELS


def main():
    for name, revision in MODELS.items():
        snapshot_download(
            name,
            revision=revision,
            allow_patterns=["*.json", "model.safetensors", "*.txt", "*.model"],
        )
    if platform.system() == "Darwin" and platform.machine() == "arm64":
        snapshot_download(
            "mlx-community/Qwen3-1.7B-4bit",
            revision="3b1b1768f8f8cf8351c712464f906e86c2b8269e",
            local_dir=Path(".models/qwen3"),
            allow_patterns=["*.json", "model.safetensors", "*.txt"],
        )
    print("模型已准备好。在 .env 启用 RG_SEMANTIC=1，按需选择 RG_PROVIDER。")


if __name__ == "__main__":
    main()
