"""ChromaDB metadata must be flat scalars.

The multimodal chunker attaches an ``agent_trace`` JSON string today, but a
re-ingest hit ``Expected metadata value to be a str, int, float, bool, ...``
because nested dicts reached Chroma. ``_flatten_metadata`` is the single
guard against that regression.
"""
from __future__ import annotations

import json

from src.rag.vector_store import _flatten_metadata


SCALAR_TYPES = (str, int, float, bool)


def test_nested_dict_is_serialized():
    flat = _flatten_metadata({"token_usage": {"prompt_tokens": 3}})

    assert isinstance(flat["token_usage"], str)
    assert json.loads(flat["token_usage"]) == {"prompt_tokens": 3}


def test_list_is_serialized_not_dropped():
    flat = _flatten_metadata({"tags": ["a", "b"]})

    assert json.loads(flat["tags"]) == ["a", "b"]


def test_scalars_and_none_pass_through():
    flat = _flatten_metadata({"n": 1, "f": 1.5, "b": True, "s": "x", "empty": None})

    assert flat == {"n": 1, "f": 1.5, "b": True, "s": "x", "empty": None}


def test_every_output_value_is_chroma_safe():
    flat = _flatten_metadata({
        "nested": {"a": {"b": 1}},
        "mixed": [1, {"c": 2}],
        "tuple": (1, 2),
        "obj": object(),
    })

    assert all(v is None or isinstance(v, SCALAR_TYPES) for v in flat.values())
