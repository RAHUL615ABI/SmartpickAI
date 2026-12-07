import unittest
from datetime import date, timedelta

from backend.forecast_engine import (
    calculate_accuracy,
    calculate_replenishment,
    classify_stockout_risk,
    generate_daily_forecast,
    moving_average,
    weighted_moving_average,
)


class ForecastEngineTests(unittest.TestCase):
    def test_moving_averages_use_real_daily_values(self):
        values = [1, 2, 3, 4, 5, 6, 7]
        self.assertEqual(moving_average(values, 7), 4)
        self.assertGreater(weighted_moving_average(values, 7), 4)

    def test_insufficient_history_returns_no_predictions(self):
        history = [
            (date(2026, 12, 1), 2),
            (date(2026, 12, 2), 0),
            (date(2026, 12, 3), 1),
        ]
        result = generate_daily_forecast(
            history, date(2026, 12, 4), minimum_history_days=7
        )
        self.assertEqual(result["status"], "INSUFFICIENT_DATA")
        self.assertEqual(result["daily_predictions"], [])
        self.assertIsNone(result["predicted_demand"]["7"])

    def test_weekday_method_uses_observed_weekday_history(self):
        start = date(2026, 11, 2)
        history = []
        for offset in range(35):
            current = start + timedelta(days=offset)
            history.append((current, 5 if current.weekday() == 0 else 0))

        result = generate_daily_forecast(
            history, start + timedelta(days=35), minimum_history_days=14
        )
        self.assertEqual(result["forecast_method"], "DAY_OF_WEEK")
        self.assertEqual(result["daily_predictions"][0]["predicted_quantity"], 5)
        self.assertEqual(result["predicted_demand"]["7"], 5)
        self.assertEqual(result["predicted_demand"]["14"], 10)
        self.assertEqual(result["predicted_demand"]["30"], 25)

    def test_14_day_weighted_forecast_and_all_horizons(self):
        start = date(2026, 11, 1)
        history = [(start + timedelta(days=offset), offset % 4 + 1) for offset in range(14)]
        result = generate_daily_forecast(history, start + timedelta(days=14))
        self.assertEqual(result["forecast_method"], "WEIGHTED_MOVING_AVERAGE")
        self.assertEqual(set(result["predicted_demand"]), {"7", "14", "30"})
        self.assertEqual(len(result["daily_predictions"]), 30)

    def test_zero_demand_is_not_reported_as_a_stockout_estimate(self):
        result = classify_stockout_risk(12, 0, True)
        self.assertIsNone(result["estimated_days_until_stockout"])
        self.assertEqual(result["stockout_risk"], "LOW")
        self.assertIn("cannot currently be estimated", result["stockout_estimate_message"])

    def test_stockout_risk_boundaries_and_insufficient_data(self):
        self.assertEqual(classify_stockout_risk(2, 1, True)["stockout_risk"], "CRITICAL")
        self.assertEqual(classify_stockout_risk(4, 1, True)["stockout_risk"], "HIGH")
        self.assertEqual(classify_stockout_risk(8, 1, True)["stockout_risk"], "MEDIUM")
        self.assertEqual(classify_stockout_risk(11, 1, True)["stockout_risk"], "LOW")
        self.assertEqual(
            classify_stockout_risk(0, None, False)["stockout_risk"],
            "NO DEMAND DATA",
        )

    def test_recommendation_subtracts_pending_quantity_and_caps_at_maximum(self):
        forecast = [2.0] * 30
        result = calculate_replenishment(
            forecast,
            current_stock=10,
            pending_replenishment_quantity=20,
            lead_time_days=3,
            safety_stock_days=2,
            forecast_window_days=14,
            maximum_stock=30,
        )
        self.assertEqual(result["reorder_point"], 10)
        self.assertEqual(result["target_stock"], 30)
        self.assertEqual(result["recommended_replenishment_quantity"], 0)

        result = calculate_replenishment(
            forecast, 10, 0, 3, 2, 14, maximum_stock=30
        )
        self.assertEqual(result["recommended_replenishment_quantity"], 20)

    def test_accuracy_handles_short_history_and_zero_actuals(self):
        insufficient = calculate_accuracy([1, 2], [1, 1], minimum_evaluation_days=3)
        self.assertFalse(insufficient["available"])
        self.assertIsNone(insufficient["mae"])

        all_zero = calculate_accuracy(
            [1, 0, 1], [0, 0, 0], minimum_evaluation_days=3
        )
        self.assertTrue(all_zero["available"])
        self.assertEqual(all_zero["mae"], 2 / 3)
        self.assertIsNone(all_zero["wape"])

        measured = calculate_accuracy(
            [2, 4], [0, 5], minimum_evaluation_days=2
        )
        self.assertEqual(measured["mae"], 1.5)
        self.assertEqual(measured["wape"], 60)


if __name__ == "__main__":
    unittest.main()
