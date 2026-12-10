"""本地 BGE 向量化。只读取已有模型，不自动联网下载。"""

import hashlib
import threading
from pathlib import Path

from nonebot import get_plugin_config

from ..config import Config

config = get_plugin_config(Config)
_model = None
_lock = threading.RLock()
_CHUNK_OVERLAP = 32
_CHUNK_TOKEN_RESERVE = 16


def model_path() -> Path:
    if config.embedding_model_path is None:
        raise RuntimeError("请配置 EMBEDDING_MODEL_PATH")
    path = config.embedding_model_path.expanduser().resolve()
    if not path.is_dir():
        raise RuntimeError("EMBEDDING_MODEL_PATH 指向的本地模型目录不存在")
    return path


def fingerprint() -> str:
    """权重与配置变化时拒绝复用旧向量，避免混合不同向量空间。"""
    path = model_path()
    files = sorted(
        p
        for p in path.rglob("*")
        if p.is_file() and p.suffix in {".json", ".txt", ".bin", ".safetensors"}
    )
    if not any(p.suffix in {".bin", ".safetensors"} for p in files):
        raise RuntimeError("本地模型目录缺少权重文件")
    digest = hashlib.sha256(config.embedding_query_prefix.encode())
    for file in files:
        digest.update(str(file.relative_to(path)).encode())
        with file.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    return digest.hexdigest()


def _load_model():
    global _model
    if _model is None:
        import torch
        from sentence_transformers import SentenceTransformer

        torch.set_num_threads(config.embedding_cpu_threads)
        _model = SentenceTransformer(
            str(model_path()),
            device="cpu",
            local_files_only=True,
            trust_remote_code=False,
        )
    return _model


def split_text(text: str) -> list[str]:
    """按模型 token 边界切分消息，片段之间保留少量重叠。"""
    if not text.strip():
        raise ValueError("向量化内容不能为空")
    with _lock:
        model = _load_model()
        max_length = model.max_seq_length
        if max_length is None:
            raise ValueError("无法获取向量模型的最大输入长度")
        tokenizer = model.tokenizer
        offsets = tokenizer(
            text,
            add_special_tokens=False,
            return_offsets_mapping=True,
            truncation=False,
            verbose=False,
        )["offset_mapping"]
        size = max_length - tokenizer.num_special_tokens_to_add(pair=False)
        if len(offsets) <= size:
            return [text]
        size -= _CHUNK_TOKEN_RESERVE
        if size <= _CHUNK_OVERLAP:
            raise ValueError("向量模型的最大输入长度不足以切分消息")
        chunks = []
        start = 0
        while start < len(offsets):
            end = min(start + size, len(offsets))
            left = 0 if start == 0 else offsets[start][0]
            right = len(text) if end == len(offsets) else offsets[end - 1][1]
            chunks.append(text[left:right])
            if end == len(offsets):
                break
            start = end - _CHUNK_OVERLAP
        return chunks


def encode(texts: list[str], *, query: bool = False) -> list[list[float]]:
    """同步 CPU 运算；调用者必须使用 asyncio.to_thread。"""
    if not texts or any(
        not isinstance(text, str) or not text.strip() for text in texts
    ):
        raise ValueError("向量化内容不能为空")
    with _lock:
        model = _load_model()
        inputs = (
            [config.embedding_query_prefix + text for text in texts] if query else texts
        )
        tokens = model.tokenizer(inputs, truncation=False, verbose=False)["input_ids"]
        max_length = model.max_seq_length
        if max_length is None:
            raise ValueError("无法获取向量模型的最大输入长度")
        if any(len(item) > max_length for item in tokens):
            raise ValueError(
                "内容超过向量模型长度限制，请先分段或缩短查询；不会静默截断"
            )
        return model.encode(
            inputs,
            normalize_embeddings=True,
            show_progress_bar=False,
        ).tolist()
