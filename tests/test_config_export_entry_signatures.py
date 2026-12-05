"""Export entry builders take ``include_secrets`` as a required keyword: a caller that forgets it fails loudly."""
from __future__ import annotations

import pytest

from looper.agents import config_transfer as transfer


@pytest.mark.parametrize("builder, args", [
    (transfer.schedule_entry, ({}, {})),
    (transfer.layer_entry, ({},)),
])
def test_include_secrets_is_required_and_keyword_only(builder, args):
    with pytest.raises(TypeError):
        builder(*args)
    with pytest.raises(TypeError):
        builder(*args, False)
