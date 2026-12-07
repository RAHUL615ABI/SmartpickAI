"""Lightweight statistical forecasts over daily fulfilled order demand."""

from datetime import date, timedelta
from math import ceil, floor
from typing import Dict, List, Optional, Sequence, Tuple


DemandPoint = Tuple[date, float]


def _round_units(quantity: float) -> int:
    return int(floor(quantity + 0.5))


def moving_average(values: Sequence[float], window_days: int) -> float:
    if window_days <= 0:
        raise ValueError("window_days must be positive")
    window = values[-window_days:]
    return sum(window) / len(window) if window else 0.0


def weighted_moving_average(values: Sequence[float], window_days: int) -> float:
    if window_days <= 0:
        raise ValueError("window_days must be positive")
    window = values[-window_days:]
    if not window:
        return 0.0
    weights = range(1, len(window) + 1)
    weight_total = sum(weights)
    return sum(value * weight for value, weight in zip(window, weights)) / weight_total


def generate_daily_forecast(
    history: Sequence[DemandPoint],
    forecast_start: date,
    horizon_days: int = 30,
    minimum_history_days: int = 14,
    minimum_demand_days: int = 3,
    weighted_window_days: int = 14,
    day_of_week_min_weeks: int = 4,
) -> dict:
    if horizon_days <= 0:
        raise ValueError("horizon_days must be positive")
    if minimum_history_days <= 0 or minimum_demand_days <= 0:
        raise ValueError("minimum history and demand days must be positive")
    if weighted_window_days <= 0 or day_of_week_min_weeks <= 0:
        raise ValueError("forecast windows must be positive")

    ordered_history = sorted(history, key=lambda point: point[0])
    if any(quantity < 0 for _, quantity in ordered_history):
        raise ValueError("daily demand cannot be negative")

    values = [float(quantity) for _, quantity in ordered_history]
    demand_days = sum(quantity > 0 for quantity in values)
    history_days = len(values)
    base_result = {
        "status": "INSUFFICIENT_DATA",
        "history_days": history_days,
        "demand_days": demand_days,
        "forecast_method": None,
        "confidence_level": None,
        "confidence_score": None,
        "historical_average_daily_demand": None,
        "moving_averages": {},
        "predicted_daily_demand": None,
        "predicted_demand": {"7": None, "14": None, "30": None},
        "daily_predictions": [],
        "demand_trend": None,
    }

    if history_days < minimum_history_days or demand_days < minimum_demand_days:
        return base_result

    for window in (7, 14, 30):
        if history_days >= window:
            base_result["moving_averages"][str(window)] = moving_average(values, window)

    weekday_samples = {weekday: [] for weekday in range(7)}
    for demand_date, quantity in ordered_history:
        weekday_samples[demand_date.weekday()].append(float(quantity))

    use_weekday_pattern = (
        history_days >= 7 * day_of_week_min_weeks
        and demand_days >= day_of_week_min_weeks
        and all(
            len(samples) >= day_of_week_min_weeks
            for samples in weekday_samples.values()
        )
    )

    if use_weekday_pattern:
        forecast_method = "DAY_OF_WEEK"
        weekday_averages = {
            weekday: sum(samples) / len(samples)
            for weekday, samples in weekday_samples.items()
        }
        daily_values = [
            weekday_averages[(forecast_start + timedelta(days=offset)).weekday()]
            for offset in range(horizon_days)
        ]
    else:
        forecast_window = min(weighted_window_days, history_days)
        if history_days >= weighted_window_days and demand_days >= 5:
            forecast_method = "WEIGHTED_MOVING_AVERAGE"
            daily_average = weighted_moving_average(values, forecast_window)
        else:
            forecast_method = "MOVING_AVERAGE"
            daily_average = moving_average(values, min(7, history_days))
        daily_values = [daily_average] * horizon_days

    if history_days >= 90 and demand_days >= 20:
        confidence_level = "HIGH"
    elif history_days >= 30 and demand_days >= 8:
        confidence_level = "MEDIUM"
    else:
        confidence_level = "LOW"

    confidence_score = round(
        100 * (
            0.6 * min(history_days / 90, 1.0)
            + 0.4 * min(demand_days / 20, 1.0)
        )
    )
    history_window = values[-min(30, history_days):]
    historical_average = sum(history_window) / len(history_window)
    recent_average = moving_average(values, min(7, history_days))
    previous_average = (
        moving_average(values[:-7], 7)
        if history_days >= 14
        else None
    )
    if previous_average is None:
        demand_trend = "INSUFFICIENT_DATA"
    elif recent_average > previous_average:
        demand_trend = "INCREASING"
    elif recent_average < previous_average:
        demand_trend = "DECREASING"
    else:
        demand_trend = "STABLE"

    daily_predictions = [
        {
            "forecast_date": (forecast_start + timedelta(days=offset)).isoformat(),
            "predicted_quantity": quantity,
            "horizon_day": offset + 1,
        }
        for offset, quantity in enumerate(daily_values)
    ]
    predicted_demand = {}
    for horizon in (7, 14, 30):
        if horizon <= horizon_days:
            predicted_demand[str(horizon)] = _round_units(sum(daily_values[:horizon]))

    base_result.update({
        "status": "READY",
        "forecast_method": forecast_method,
        "confidence_level": confidence_level,
        "confidence_score": confidence_score,
        "historical_average_daily_demand": historical_average,
        "predicted_daily_demand": sum(daily_values) / len(daily_values),
        "predicted_demand": predicted_demand,
        "daily_predictions": daily_predictions,
        "demand_trend": demand_trend,
    })
    return base_result


def classify_stockout_risk(
    current_stock: int,
    predicted_daily_demand: Optional[float],
    has_sufficient_data: bool,
    critical_days: int = 2,
    high_days: int = 5,
    medium_days: int = 10,
) -> dict:
    if not has_sufficient_data:
        return {
            "estimated_days_until_stockout": None,
            "stockout_risk": "NO DEMAND DATA",
            "stockout_estimate_message": "Insufficient historical demand data.",
        }
    if predicted_daily_demand is None or predicted_daily_demand <= 0:
        return {
            "estimated_days_until_stockout": None,
            "stockout_risk": "LOW",
            "stockout_estimate_message": "Stockout cannot currently be estimated at zero predicted demand.",
        }

    days_until_stockout = current_stock / predicted_daily_demand
    if days_until_stockout <= critical_days:
        risk = "CRITICAL"
    elif days_until_stockout <= high_days:
        risk = "HIGH"
    elif days_until_stockout <= medium_days:
        risk = "MEDIUM"
    else:
        risk = "LOW"

    return {
        "estimated_days_until_stockout": round(days_until_stockout, 1),
        "stockout_risk": risk,
        "stockout_estimate_message": None,
    }


def calculate_replenishment(
    forecast_daily_predictions: Sequence[float],
    current_stock: int,
    pending_replenishment_quantity: int,
    lead_time_days: int,
    safety_stock_days: int,
    forecast_window_days: int,
    maximum_stock: Optional[int] = None,
) -> dict:
    if lead_time_days <= 0 or safety_stock_days < 0 or forecast_window_days <= 0:
        raise ValueError("lead time and forecast window must be positive")
    if current_stock < 0 or pending_replenishment_quantity < 0:
        raise ValueError("stock quantities cannot be negative")

    if not forecast_daily_predictions:
        return {
            "lead_time_demand": None,
            "safety_stock": None,
            "reorder_point": None,
            "target_stock": None,
            "pending_replenishment_quantity": pending_replenishment_quantity,
            "recommended_replenishment_quantity": 0,
        }

    daily_average = sum(forecast_daily_predictions) / len(forecast_daily_predictions)
    lead_time_values = list(forecast_daily_predictions[:lead_time_days])
    if len(lead_time_values) < lead_time_days:
        lead_time_values.extend(
            [daily_average] * (lead_time_days - len(lead_time_values))
        )
    lead_time_demand = ceil(sum(lead_time_values))
    safety_stock = ceil(daily_average * safety_stock_days)
    reorder_point = lead_time_demand + safety_stock

    target_values = list(forecast_daily_predictions[:forecast_window_days])
    if len(target_values) < forecast_window_days:
        target_values.extend(
            [daily_average] * (forecast_window_days - len(target_values))
        )
    target_stock = ceil(sum(target_values)) + safety_stock
    if maximum_stock is not None:
        target_stock = min(target_stock, maximum_stock)

    recommended_quantity = max(
        0,
        target_stock - current_stock - pending_replenishment_quantity
    )
    return {
        "lead_time_demand": lead_time_demand,
        "safety_stock": safety_stock,
        "reorder_point": reorder_point,
        "target_stock": target_stock,
        "pending_replenishment_quantity": pending_replenishment_quantity,
        "recommended_replenishment_quantity": recommended_quantity,
    }


def calculate_accuracy(
    predictions: Sequence[float],
    actuals: Sequence[float],
    minimum_evaluation_days: int = 7,
) -> dict:
    if len(predictions) != len(actuals):
        raise ValueError("predictions and actuals must have equal lengths")
    if any(value < 0 for value in predictions) or any(value < 0 for value in actuals):
        raise ValueError("demand quantities cannot be negative")
    if len(predictions) < minimum_evaluation_days:
        return {
            "available": False,
            "message": "Not enough data to evaluate accuracy.",
            "evaluation_days": len(predictions),
            "mae": None,
            "wape": None,
        }

    absolute_errors = [
        abs(predicted - actual)
        for predicted, actual in zip(predictions, actuals)
    ]
    actual_total = sum(actuals)
    wape = (
        sum(absolute_errors) / actual_total * 100
        if actual_total > 0
        else None
    )
    return {
        "available": True,
        "message": (
            None if actual_total > 0
            else "WAPE unavailable because actual demand was zero."
        ),
        "evaluation_days": len(predictions),
        "mae": sum(absolute_errors) / len(absolute_errors),
        "wape": wape,
    }
