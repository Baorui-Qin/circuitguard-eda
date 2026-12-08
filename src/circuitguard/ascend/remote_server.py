#!/usr/bin/env python3
"""Serve a local Hugging Face causal LM on Ascend NPU through an OpenAI-style API."""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from transformers import AutoModelForCausalLM, AutoTokenizer

try:
    from transformers.cache_utils import DynamicCache
    if not hasattr(DynamicCache, "from_legacy_cache"):
        @classmethod
        def _from_legacy_cache(cls, past_key_values=None):
            cache = cls()
            if past_key_values is not None:
                for layer_idx, (key, value) in enumerate(past_key_values):
                    cache.update(key, value, layer_idx)
            return cache
        DynamicCache.from_legacy_cache = _from_legacy_cache
    if not hasattr(DynamicCache, "to_legacy_cache"):
        def _to_legacy_cache(self):
            return tuple((layer.keys, layer.values) for layer in self.layers)

        DynamicCache.to_legacy_cache = _to_legacy_cache
except ImportError:
    pass

DEVICE = "npu:0"
_model = None
_tokenizer = None
_dtype = None
_model_id = ""

app = FastAPI()


class ChatCompletionRequest(BaseModel):
    messages: list[dict[str, Any]]
    model: str | None = None
    max_tokens: int = Field(default=512, gt=0)
    temperature: float = 0.0
    top_p: float = Field(default=1.0, gt=0.0, le=1.0)


def load_model(model_path: str, model_id: str) -> None:
    """Load the model before serving so readiness implies it can accept requests."""
    global _model, _tokenizer, _dtype, _model_id
    import torch
    import torch_npu  # noqa: F401  (registers torch.npu)

    tokenizer = AutoTokenizer.from_pretrained(model_path, trust_remote_code=True)
    model = None
    try:
        model = AutoModelForCausalLM.from_pretrained(
            model_path, trust_remote_code=True, torch_dtype=torch.bfloat16
        )
        model.to(device=DEVICE, dtype=torch.bfloat16)
        dtype = torch.bfloat16
    except (RuntimeError, TypeError) as exc:
        print(f"bfloat16 is unavailable ({exc}); falling back to float16", file=sys.stderr)
        if model is not None:
            del model
        dtype = torch.float16
        model = AutoModelForCausalLM.from_pretrained(
            model_path, trust_remote_code=True, torch_dtype=dtype
        )
        model.to(device=DEVICE, dtype=dtype)
    model.eval()
    _tokenizer = tokenizer
    _model = model
    _dtype = dtype
    _model_id = model_id


def _format_messages(messages: list[dict[str, Any]], tokenizer) -> str:
    if getattr(tokenizer, "chat_template", None):
        try:
            return tokenizer.apply_chat_template(
                messages, tokenize=False, add_generation_prompt=True
            )
        except Exception:
            folded_messages = []
            pending_system_texts = []
            for message in messages:
                role = message.get("role", "user")
                content = message.get("content", "")
                if role == "system":
                    pending_system_texts.append(content)
                    continue
                if role == "user" and pending_system_texts:
                    message = {
                        **message,
                        "content": "\n\n".join([*pending_system_texts, content]),
                    }
                    pending_system_texts.clear()
                folded_messages.append(message)
            if pending_system_texts:
                folded_messages.append(
                    {"role": "user", "content": "\n\n".join(pending_system_texts)}
                )

            try:
                return tokenizer.apply_chat_template(
                    folded_messages, tokenize=False, add_generation_prompt=True
                )
            except Exception:
                pass
    return "".join(
        f"{message.get('role', 'user')}: {message.get('content', '')}\n"
        for message in messages
    ) + "assistant:"


@app.get("/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "model_id": _model_id,
        "device": str(DEVICE),
        "dtype": str(_dtype).removeprefix("torch."),
    }


@app.get("/v1/models")
def models() -> dict[str, Any]:
    return {
        "object": "list",
        "data": [
            {
                "id": _model_id,
                "object": "model",
                "created": 0,
                "owned_by": "circuitguard",
            }
        ],
    }


@app.post("/v1/chat/completions")
def chat_completions(request: ChatCompletionRequest) -> dict[str, Any]:
    import torch

    if _model is None or _tokenizer is None:
        raise HTTPException(status_code=503, detail="Model is not loaded")
    started = time.perf_counter()
    prompt = _format_messages(request.messages, _tokenizer)
    inputs = _tokenizer(prompt, return_tensors="pt")
    inputs = {name: value.to(DEVICE) for name, value in inputs.items()}
    generation = {
        "max_new_tokens": request.max_tokens,
        "do_sample": request.temperature > 0.0,
        "pad_token_id": _tokenizer.pad_token_id or _tokenizer.eos_token_id,
    }
    if request.temperature > 0.0:
        generation.update(
            temperature=request.temperature,
            top_p=request.top_p,
        )
    with torch.no_grad():
        output = _model.generate(**inputs, **generation)
    prompt_tokens = inputs["input_ids"].shape[-1]
    generated = output[0, prompt_tokens:]
    text = _tokenizer.decode(generated, skip_special_tokens=True).strip()
    completion_tokens = generated.shape[-1]
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": _model_id,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "length" if completion_tokens >= request.max_tokens else "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
        "latency_ms": round((time.perf_counter() - started) * 1000, 3),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-path", required=True)
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18000)
    args = parser.parse_args(argv)
    load_model(args.model_path, args.model_id)
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
