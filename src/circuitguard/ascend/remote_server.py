#!/usr/bin/env python3
"""Serve a local Hugging Face causal LM on Ascend NPU through an OpenAI-style API."""

from __future__ import annotations

import argparse
import json
import re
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
_enable_multi_eos = True
_enable_json_root_stop = True

app = FastAPI()


class ChatCompletionRequest(BaseModel):
    messages: list[dict[str, Any]]
    model: str | None = None
    max_tokens: int = Field(default=512, gt=0)
    temperature: float = 0.0
    top_p: float = Field(default=1.0, gt=0.0, le=1.0)
    stop_on_json_root: bool = True
    response_format: dict[str, Any] | None = None


_TRIE_TERMINAL = -1
_TOKENIZER_MASKS_CACHE: dict[int, tuple[list[int], list[int]]] = {}


def _build_decision_trie(
    tokenizer, decision_enum: list[str] | tuple[str, ...]
) -> dict[int, Any]:
    trie: dict[int, Any] = {}
    for option in decision_enum:
        token_ids = tokenizer.encode(f'"{option}"', add_special_tokens=False)
        if not token_ids:
            continue
        node = trie
        for token_id in token_ids:
            node = node.setdefault(int(token_id), {})
        node[_TRIE_TERMINAL] = True
    if not trie:
        raise ValueError("decision_enum produced no non-empty token encodings")
    return trie


def _walk_decision_trie(
    trie: dict[int, Any], prefix_ids: list[int] | tuple[int, ...]
) -> tuple[list[int], bool]:
    node = trie
    for token_id in prefix_ids:
        if token_id not in node:
            return [], False
        node = node[token_id]
    return [token_id for token_id in node if token_id != _TRIE_TERMINAL], (
        _TRIE_TERMINAL in node
    )


def _is_valid_json_value_first_token(decoded_piece: str) -> bool:
    stripped = decoded_piece.lstrip(" \t\r\n")
    if not stripped:
        return False
    if not (
        stripped[0] in {'"', "{", "[", "-"}
        or stripped[0].isdigit()
        or stripped[0] in {"t", "f", "n"}
    ):
        return False
    if ("\n" in stripped or "\r" in stripped) and _in_open_json_string(stripped):
        return False
    return True


def _in_open_json_string(text: str) -> bool:
    in_string = False
    escaped = False
    for char in text.lstrip():
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
    return in_string


def _sanitize_json_string_body(raw_body: str) -> str:
    sanitized = []
    index = 0
    while index < len(raw_body):
        char = raw_body[index]
        if char == "\\" and index + 1 < len(raw_body):
            following = raw_body[index + 1]
            if following in {'"', "\\", "/", "b", "f", "n", "r", "t"}:
                sanitized.append(char + following)
                index += 2
                continue
        if char == "\n":
            sanitized.append("\\n")
        elif char == "\r":
            sanitized.append("\\r")
        elif char == "\t":
            sanitized.append("\\t")
        elif ord(char) >= 0x20:
            sanitized.append(char)
        index += 1
    return "".join(sanitized)


def _repair_truncated_json_value(text: str) -> str:
    output: list[str] = []
    stack: list[str] = []
    in_string = False
    escaped = False
    for char in text:
        if in_string:
            if escaped:
                if char == "\n":
                    output.append("\\n")
                elif char == "\r":
                    output.append("\\r")
                elif char == "\t":
                    output.append("\\t")
                elif ord(char) >= 0x20:
                    output.append(char)
                escaped = False
            elif char == "\\":
                output.append(char)
                escaped = True
            elif char == '"':
                output.append(char)
                in_string = False
            elif char == "\n":
                output.append("\\n")
            elif char == "\r":
                output.append("\\r")
            elif char == "\t":
                output.append("\\t")
            elif ord(char) >= 0x20:
                output.append(char)
            continue

        output.append(char)
        if char == '"':
            in_string = True
        elif char == "{":
            stack.append("}")
        elif char == "[":
            stack.append("]")
        elif char in {"}", "]"} and stack and char == stack[-1]:
            stack.pop()

    if in_string:
        if escaped:
            output.pop()
        output.append('"')
    candidate = "".join(output).rstrip()
    while candidate.endswith((",", ":")):
        candidate = candidate[:-1].rstrip()

    if stack and stack[-1] == "}":
        dangling_key = re.search(r',\s*"(?:\\.|[^"\\])*"\s*$', candidate)
        if dangling_key:
            candidate = candidate[: dangling_key.start()].rstrip()

    candidate += "".join(reversed(stack))
    try:
        json.loads(candidate)
        return candidate
    except (json.JSONDecodeError, ValueError):
        pass

    scalar = text.strip()
    for initial, completed in (("t", "true"), ("f", "false"), ("n", "null")):
        if scalar.startswith(initial) and completed.startswith(scalar):
            return completed
    try:
        parsed = json.loads(scalar)
        if isinstance(parsed, (int, float)) and not isinstance(parsed, bool):
            return scalar
    except (json.JSONDecodeError, ValueError):
        pass
    return json.dumps(scalar)


def _extract_balanced_json_value(
    text: str, *, require_scalar_delimiter: bool = False
) -> tuple[str, bool]:
    value = text.lstrip()
    if not value:
        return '""', False

    if value[0] == '"':
        accumulated = ['"']
        escaped = False
        for char in value[1:]:
            if escaped:
                if char == "\n":
                    accumulated.append("\\n")
                elif char == "\r":
                    accumulated.append("\\r")
                elif char == "\t":
                    accumulated.append("\\t")
                elif ord(char) >= 0x20:
                    accumulated.append(char)
                escaped = False
            elif char == "\\":
                accumulated.append(char)
                escaped = True
            elif char == '"':
                accumulated.append(char)
                return "".join(accumulated), True
            elif char == "\n":
                accumulated.append("\\n")
            elif char == "\r":
                accumulated.append("\\r")
            elif char == "\t":
                accumulated.append("\\t")
            elif ord(char) >= 0x20:
                accumulated.append(char)
        return _repair_truncated_json_value(value), False

    if value[0] in {"{", "["}:
        closers = []
        accumulated = []
        in_string = False
        escaped = False
        for char in value:
            if in_string:
                if escaped:
                    if char == "\n":
                        accumulated.append("\\n")
                    elif char == "\r":
                        accumulated.append("\\r")
                    elif char == "\t":
                        accumulated.append("\\t")
                    elif ord(char) >= 0x20:
                        accumulated.append(char)
                    escaped = False
                elif char == "\\":
                    accumulated.append(char)
                    escaped = True
                elif char == '"':
                    accumulated.append(char)
                    in_string = False
                elif char == "\n":
                    accumulated.append("\\n")
                elif char == "\r":
                    accumulated.append("\\r")
                elif char == "\t":
                    accumulated.append("\\t")
                elif ord(char) >= 0x20:
                    accumulated.append(char)
                continue

            if char == '"':
                in_string = True
            elif char == "{":
                closers.append("}")
            elif char == "[":
                closers.append("]")
            elif char in {"}", "]"} and char == closers[-1]:
                closers.pop()
            accumulated.append(char)
            if not closers:
                balanced = "".join(accumulated)
                try:
                    json.loads(balanced)
                except (json.JSONDecodeError, ValueError):
                    balanced = _repair_truncated_json_value(balanced)
                return balanced, True
        return _repair_truncated_json_value(value), False

    if value[0] == "-" or value[0].isdigit() or value[0] in {"t", "f", "n"}:
        token = []
        delim_seen = False
        for char in value:
            if char in {",", "}", "]"} or char.isspace():
                delim_seen = True
                break
            token.append(char)
        scalar = "".join(token)
        try:
            json.loads(scalar)
            return scalar, delim_seen or not require_scalar_delimiter
        except (json.JSONDecodeError, ValueError):
            return _repair_truncated_json_value(scalar), False

    return json.dumps(value.strip()), False


def _get_tokenizer_masks(tokenizer) -> tuple[list[int], list[int]]:
    cached = _TOKENIZER_MASKS_CACHE.get(id(tokenizer))
    if cached is not None:
        return cached
    first_token_allowed_ids = []
    newline_token_ids = []
    convert = getattr(tokenizer, "convert_tokens_to_string", None)
    for token_text, token_id in tokenizer.get_vocab().items():
        if (
            not isinstance(token_id, int)
            or isinstance(token_id, bool)
            or token_id < 0
        ):
            continue
        decoded = convert([token_text]) if convert else token_text
        if _is_valid_json_value_first_token(decoded):
            first_token_allowed_ids.append(token_id)
        if "\n" in decoded or "\r" in decoded:
            newline_token_ids.append(token_id)
    masks = first_token_allowed_ids, newline_token_ids
    _TOKENIZER_MASKS_CACHE[id(tokenizer)] = masks
    return masks


def load_model(model_path: str, model_id: str, disable_jit_compile: bool = False) -> None:
    """Load the model before serving so readiness implies it can accept requests."""
    global _model, _tokenizer, _dtype, _model_id
    import torch
    import torch_npu  # noqa: F401  (registers torch.npu)

    if disable_jit_compile and hasattr(torch, "npu") and hasattr(torch.npu, "set_compile_mode"):
        torch.npu.set_compile_mode(jit_compile=False)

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


def _collect_eos_token_ids(tokenizer, model) -> list[int]:
    candidates = [getattr(getattr(model, "generation_config", None), "eos_token_id", None)]
    configured = candidates[0]
    if configured is not None and not isinstance(configured, int):
        try:
            candidates.extend(configured)
        except TypeError:
            pass
    candidates.append(getattr(tokenizer, "eos_token_id", None))
    candidates.extend(
        tokenizer.convert_tokens_to_ids(token)
        for token in ("<|im_end|>", "<|eot_id|>", "<end_of_turn>", "<｜end▁of▁sentence｜>")
    )
    unk_token_id = getattr(tokenizer, "unk_token_id", None)
    eos_ids = []
    for token_id in candidates:
        if (
            isinstance(token_id, int)
            and not isinstance(token_id, bool)
            and token_id >= 0
            and token_id != unk_token_id
            and token_id not in eos_ids
        ):
            eos_ids.append(token_id)
    return eos_ids


class _JsonRootTracker:
    """Track the first JSON object outside optional reasoning text."""

    def is_complete(self, text: str) -> bool:
        started = False
        in_string = False
        escaped = False
        depth = 0
        visible = re.sub(
            r"<think>.*?(?:</think>|$)", "", text, flags=re.IGNORECASE | re.DOTALL
        )
        for char in visible:
            if not started:
                if char == "{":
                    started = True
                    depth = 1
                continue
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
            elif char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return True
        return False


def make_json_root_stopping_criteria(prompt_len: int, tokenizer):
    from transformers import StoppingCriteria, StoppingCriteriaList

    class JsonRootStoppingCriteria(StoppingCriteria):
        def __init__(self) -> None:
            self.tracker = _JsonRootTracker()
            self.stopped = False

        def __call__(self, input_ids, scores, **kwargs) -> bool:
            decoded = tokenizer.decode(input_ids[0, prompt_len:], skip_special_tokens=True)
            self.stopped = self.tracker.is_complete(decoded)
            return self.stopped

    return StoppingCriteriaList([JsonRootStoppingCriteria()])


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


def _generate_constrained_json(
    base_prompt: str, request: ChatCompletionRequest
) -> dict[str, Any]:
    import torch
    from transformers import (
        LogitsProcessor,
        LogitsProcessorList,
        StoppingCriteria,
        StoppingCriteriaList,
    )

    required_keys = [
        str(key)
        for key in request.response_format.get("required_keys", [])
        if isinstance(key, str) and key.strip()
    ]
    decision_enum = [
        str(value)
        for value in (
            request.response_format.get("decision_enum")
            or ["APPROVE", "FAIL", "UNKNOWN", "NEED_EVIDENCE"]
        )
        if isinstance(value, str) and value.strip()
    ]
    if "decision" in required_keys and not decision_enum:
        raise ValueError("decision_enum must contain a non-empty string")
    decision_position = str(
        request.response_format.get("decision_position") or "last"
    ).lower()

    started = time.perf_counter()
    total_completion_tokens = 0
    any_field_repaired = False
    initial_prompt_tokens = None
    pad_id = (
        _tokenizer.pad_token_id
        if _tokenizer.pad_token_id is not None
        else _tokenizer.eos_token_id
    )
    buf = "{\n"
    has_prior_field = False
    non_decision_keys = [key for key in required_keys if key != "decision"]

    def _emit_decision_field():
        nonlocal buf, total_completion_tokens, any_field_repaired, initial_prompt_tokens, has_prior_field
        sep = ",\n" if has_prior_field else ""
        buf += f'{sep}  "decision": '
        has_prior_field = True
        inputs = _tokenizer(base_prompt + buf, return_tensors="pt")
        step_inputs = {name: value.to(DEVICE) for name, value in inputs.items()}
        prompt_len = step_inputs["input_ids"].shape[-1]
        if initial_prompt_tokens is None:
            initial_prompt_tokens = int(prompt_len)
        trie = _build_decision_trie(_tokenizer, decision_enum)

        class TrieLogitsProcessor(LogitsProcessor):
            def __call__(self, input_ids, scores):
                prefix = input_ids[0, prompt_len:].tolist()
                valid_next, _ = _walk_decision_trie(trie, prefix)
                if valid_next:
                    masked_scores = torch.full_like(scores, -float("inf"))
                    masked_scores[:, valid_next] = scores[:, valid_next]
                    return masked_scores
                return scores

        class TrieStoppingCriteria(StoppingCriteria):
            def __call__(self, input_ids, scores, **kwargs):
                prefix = input_ids[0, prompt_len:].tolist()
                return _walk_decision_trie(trie, prefix)[1]

        with torch.no_grad():
            out = _model.generate(
                **step_inputs,
                max_new_tokens=16,
                do_sample=False,
                pad_token_id=pad_id,
                logits_processor=LogitsProcessorList([TrieLogitsProcessor()]),
                stopping_criteria=StoppingCriteriaList([TrieStoppingCriteria()]),
            )
        gen_ids = out[0, prompt_len:]
        total_completion_tokens += int(gen_ids.shape[-1])
        dec_text = _tokenizer.decode(gen_ids, skip_special_tokens=True).strip()
        valid_decisions = tuple(f'"{option}"' for option in decision_enum)
        if dec_text not in valid_decisions:
            dec_text = valid_decisions[0]
            any_field_repaired = True
        buf += dec_text
        del out, gen_ids, step_inputs, inputs

    first_token_allowed_ids, newline_token_ids = _get_tokenizer_masks(_tokenizer)
    if "decision" in required_keys and decision_position == "first":
        _emit_decision_field()
    for idx, key in enumerate(non_decision_keys):
        sep = ",\n" if has_prior_field else ""
        buf += f'{sep}  "{key}":'
        has_prior_field = True
        decision_pending = "decision" in required_keys and decision_position != "first"
        decision_reserve = 16 if decision_pending else 0
        remaining_fields = len(non_decision_keys) - idx
        remaining_budget = max(1, request.max_tokens - total_completion_tokens)
        tail_reserve = decision_reserve + 96 * (remaining_fields - 1)
        available_for_current = remaining_budget - tail_reserve
        per_field = (
            max(96, min(1024, available_for_current))
            if available_for_current >= 96
            else max(1, (remaining_budget - decision_reserve) // remaining_fields)
        )
        inputs = _tokenizer(base_prompt + buf, return_tensors="pt")
        step_inputs = {name: value.to(DEVICE) for name, value in inputs.items()}
        prompt_len = step_inputs["input_ids"].shape[-1]
        if initial_prompt_tokens is None:
            initial_prompt_tokens = int(prompt_len)

        class JsonValueFirstTokenProcessor(LogitsProcessor):
            def __call__(self, input_ids, scores):
                if any(
                    token_id >= scores.shape[-1]
                    for token_id in first_token_allowed_ids + newline_token_ids
                ):
                    first_token_allowed_ids[:] = [
                        token_id
                        for token_id in first_token_allowed_ids
                        if token_id < scores.shape[-1]
                    ]
                    newline_token_ids[:] = [
                        token_id
                        for token_id in newline_token_ids
                        if token_id < scores.shape[-1]
                    ]
                if input_ids.shape[-1] == prompt_len:
                    if first_token_allowed_ids:
                        masked_scores = torch.full_like(scores, -float("inf"))
                        masked_scores[:, first_token_allowed_ids] = scores[
                            :, first_token_allowed_ids
                        ]
                        return masked_scores
                    return scores
                if newline_token_ids and _in_open_json_string(
                    _tokenizer.decode(
                        input_ids[0, prompt_len:], skip_special_tokens=True
                    )
                ):
                    newline_scores = scores[:, newline_token_ids].clone()
                    scores[:, newline_token_ids] = -float("inf")
                    if not bool((scores > -1e30).any()):
                        scores[:, newline_token_ids] = newline_scores
                return scores

        class BalancedJsonValueStoppingCriteria(StoppingCriteria):
            def __call__(self, input_ids, scores, **kwargs):
                decoded = _tokenizer.decode(
                    input_ids[0, prompt_len:], skip_special_tokens=True
                )
                return _extract_balanced_json_value(
                    decoded, require_scalar_delimiter=True
                )[1]

        generation = {
            "max_new_tokens": per_field,
            "do_sample": request.temperature > 0.0,
            "pad_token_id": pad_id,
            "logits_processor": LogitsProcessorList(
                [JsonValueFirstTokenProcessor()]
            ),
            "stopping_criteria": StoppingCriteriaList(
                [BalancedJsonValueStoppingCriteria()]
            ),
        }
        if _enable_multi_eos:
            eos_ids = _collect_eos_token_ids(_tokenizer, _model)
            if eos_ids:
                generation["eos_token_id"] = eos_ids if len(eos_ids) > 1 else eos_ids[0]
        if request.temperature > 0.0:
            generation.update(
                temperature=request.temperature,
                top_p=request.top_p,
            )
        with torch.no_grad():
            out = _model.generate(**step_inputs, **generation)
        gen_ids = out[0, prompt_len:]
        total_completion_tokens += int(gen_ids.shape[-1])
        raw_val = _tokenizer.decode(gen_ids, skip_special_tokens=True)
        clean_val, hit_stop = _extract_balanced_json_value(raw_val)
        if not hit_stop:
            any_field_repaired = True
        buf += (" " if not clean_val.startswith((" ", "\n")) else "") + clean_val
        del out, gen_ids, step_inputs, inputs

    if "decision" in required_keys and decision_position != "first":
        _emit_decision_field()
    buf += "\n}"
    parsed = json.loads(buf)
    if not isinstance(parsed, dict) or not all(key in parsed for key in required_keys):
        raise ValueError("constrained generation did not produce all required keys")
    if hasattr(torch, "npu") and hasattr(torch.npu, "empty_cache"):
        torch.npu.empty_cache()
    elapsed_s = time.perf_counter() - started
    prompt_tokens = int(initial_prompt_tokens or 0)
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": _model_id,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": buf},
                "finish_reason": "length" if any_field_repaired else "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": total_completion_tokens,
            "total_tokens": prompt_tokens + total_completion_tokens,
        },
        "latency_ms": round(elapsed_s * 1000, 3),
        "output_tok_per_s": (
            round(total_completion_tokens / elapsed_s, 2) if elapsed_s > 0 else 0.0
        ),
        "truncated": bool(any_field_repaired),
        "constrained_decoding": True,
    }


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
    if (
        isinstance(request.response_format, dict)
        and request.response_format.get("type") == "json_schema"
    ):
        req_keys = [
            str(k)
            for k in (request.response_format.get("required_keys") or [])
            if isinstance(k, str) and k.strip()
        ]
        if req_keys:
            return _generate_constrained_json(
                _format_messages(request.messages, _tokenizer), request
            )
    started = time.perf_counter()
    prompt = _format_messages(request.messages, _tokenizer)
    inputs = _tokenizer(prompt, return_tensors="pt")
    inputs = {name: value.to(DEVICE) for name, value in inputs.items()}
    generation = {
        "max_new_tokens": request.max_tokens,
        "do_sample": request.temperature > 0.0,
        "pad_token_id": (
            _tokenizer.pad_token_id
            if _tokenizer.pad_token_id is not None
            else _tokenizer.eos_token_id
        ),
    }
    if _enable_multi_eos:
        eos_ids = _collect_eos_token_ids(_tokenizer, _model)
        if eos_ids:
            generation["eos_token_id"] = eos_ids if len(eos_ids) > 1 else eos_ids[0]
    stopping_criteria = None
    if _enable_json_root_stop and request.stop_on_json_root:
        stopping_criteria = make_json_root_stopping_criteria(
            inputs["input_ids"].shape[-1], _tokenizer
        )
        generation["stopping_criteria"] = stopping_criteria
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
    completion_tokens = int(generated.shape[-1])
    stopped_on_json_root = bool(
        stopping_criteria is not None and stopping_criteria[0].stopped
    )
    elapsed_s = time.perf_counter() - started
    truncated = (completion_tokens >= request.max_tokens) and not stopped_on_json_root
    del output, generated, inputs
    if hasattr(torch, "npu") and hasattr(torch.npu, "empty_cache"):
        torch.npu.empty_cache()
    return {
        "id": f"chatcmpl-{uuid.uuid4().hex}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": _model_id,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "length" if truncated else "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
        "latency_ms": round(elapsed_s * 1000, 3),
        "output_tok_per_s": round(completion_tokens / elapsed_s, 2) if elapsed_s > 0 else 0.0,
        "truncated": bool(truncated),
    }


def main(argv: list[str] | None = None) -> int:
    global _enable_multi_eos, _enable_json_root_stop
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-path", required=True)
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18000)
    parser.add_argument("--disable-jit-compile", action="store_true")
    parser.add_argument("--disable-multi-eos", action="store_true")
    parser.add_argument("--disable-json-root-stop", action="store_true")
    args = parser.parse_args(argv)
    _enable_multi_eos = not args.disable_multi_eos
    _enable_json_root_stop = not args.disable_json_root_stop
    load_model(
        args.model_path,
        args.model_id,
        disable_jit_compile=args.disable_jit_compile,
    )
    uvicorn.run(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
