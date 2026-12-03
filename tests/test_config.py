from decimal import Decimal

import pytest
from pydantic import ValidationError

from enterprisesim.config import CompanyConfig, load_config


def test_company_specification():
    config = load_config()
    assert config.name == "Meridian Industrial Systems Ltd"
    assert config.annual_revenue_target == Decimal("80000000")
    assert config.employee_count == 350 and config.facility_count == 2
    assert config.transaction_currencies == ["GBP", "EUR", "USD"]
    assert config.gross_margin_target == Decimal(".32")
    assert config.ebitda_margin_target == Decimal(".12")
    assert (config.historical_start, config.historical_end, config.forecast_start, config.forecast_end) == (2021, 2025, 2026, 2030)


@pytest.mark.parametrize("changes", [
    {"employee_count": -1},
    {"random_seed": -1},
    {"gross_margin_target": "1.1"},
    {"ebitda_margin_target": "0.1234567"},
    {"forecast_start": 2025},
    {"transaction_currencies": ["USD"]},
    {"transaction_currencies": ["GBP", "gbp"]},
    {"annual_revenue_target": "1"},
    {"opening_balances": {"1000": "1", "3000": "2"}},
    {"opening_balances": {"9999": "1"}},
    {"unexpected": True},
])
def test_invalid_config(changes):
    data = load_config().model_dump()
    data.update(changes)
    with pytest.raises(ValidationError):
        CompanyConfig.model_validate(data)


def test_config_file_validation(tmp_path):
    path = tmp_path / "company.json"
    path.write_text('{"name": "incomplete"}', encoding="utf-8")
    with pytest.raises(ValidationError):
        load_config(path)
