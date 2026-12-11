from decimal import Decimal

from futuris.api.routers.webhooks import _json_safe


def test_json_safe_converts_nested_oracle_decimal_values():
    payload = {
        "confidence": Decimal("0.85"),
        "count": Decimal("4"),
        "items": [{"score": Decimal("2.5")}],
    }

    result = _json_safe(payload)

    assert result == {"confidence": 0.85, "count": 4, "items": [{"score": 2.5}]}
    assert type(result["count"]) is int
    assert type(result["confidence"]) is float
