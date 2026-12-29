from trading_max.portfolio_math import benchmark_comparison


def test_price_cannot_fill_a_missing_close():
    points = [{"date": "2026-08-03", "totalTwr": 0}, {"date": "2026-08-04", "totalTwr": 0.1}]
    series = {"SYN": [{"date": "2026-08-03", "close": 100}, {"date": "2026-08-04", "price": 110}]}
    result = benchmark_comparison(points, "total", series, ["SYN"])
    assert result["missing"]
    assert result["comparisons"] == []
