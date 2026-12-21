from __future__ import annotations

import pytest

from bridge.models import Harness, TaskSpec


def _raw(**kw):
    d = {
        "harness": "cursor",
        "description": "d",
        "success_criteria": ["c"],
        "verification": ["true"],
        "repo_path": "/tmp",
    }
    d.update(kw)
    return d


@pytest.mark.parametrize("value", [None, ""])
def test_timeout_unset_means_default(value):
    spec = TaskSpec.from_dict(_raw(timeout_s=value))
    assert spec.timeout_s is None and spec.harness is Harness.CURSOR
    assert "timeout_s must be positive" not in spec.validate()


@pytest.mark.parametrize("value", [0, -5, "0"])
def test_zero_or_negative_timeout_is_rejected(value):
    spec = TaskSpec.from_dict(_raw(timeout_s=value))
    assert spec.timeout_s == int(value)
    assert "timeout_s must be positive" in spec.validate()


def test_positive_timeout_kept():
    assert TaskSpec.from_dict(_raw(timeout_s="90")).timeout_s == 90


def test_bad_timeout_raises_value_error():
    with pytest.raises(ValueError):
        TaskSpec.from_dict(_raw(timeout_s="soon"))
