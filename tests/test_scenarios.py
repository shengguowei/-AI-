"""12 个业务场景端到端：与 `scripts/verify.py` 共用同一份 YAML，避免两套断言漂移。"""

from __future__ import annotations

import pytest

from mock.scenarios import runner

SCENARIOS = runner.load_all()


@pytest.mark.parametrize("scenario", SCENARIOS, ids=[item["id"] for item in SCENARIOS])
def test_scenario(client, scenario):
    result = runner.run(scenario, client)
    assert result["passed"], result["failure"]
