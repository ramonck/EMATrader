"""Confirmed reversal setups used to defer conflicting EMA entries."""

from dataclasses import dataclass
from itertools import groupby
from statistics import mean, pstdev


@dataclass
class Setup:
    bar: int
    extreme: float
    trigger: float
    rsi: float


def average(old, value, period, wilder=False):
    if old is None:
        return value
    weight = 1 / period if wilder else 2 / (period + 1)
    return old + weight * (value - old)


def higher_trend(candles, step):
    size = 16 * step
    trend = {}
    ema = None
    for slot, group in groupby(candles, lambda candle: (candle.time - 1) // size):
        rows = list(group)
        end = (slot + 1) * size
        if [row.time for row in rows] != list(range(end - size + step, end + step, step)):
            continue
        close = rows[-1].close
        ema = average(ema, close, 50)
        trend[end] = (close > ema) - (close < ema)
    return trend


def reversal_signals(candles, step):
    """Yield timestamp and confirmed long/short flags using closed OHLCV only."""
    regimes = higher_trend(candles, step)
    higher_step = 16 * step
    previous = None
    esa = deviation = wave = fast = slow = atr = gain = loss = rsi_average = None
    plus = minus = adx = smooth_flow = None
    waves, rsis, flows = [], [], []
    armed = [None, None]
    last_pivot = [None, None]
    divergence_bar = [None, None]
    for i, candle in enumerate(candles):
        before = previous or candle
        previous = candle
        hlc = (candle.high + candle.low + candle.close) / 3
        esa = average(esa, hlc, 9)
        deviation = average(deviation, abs(hlc - esa), 9)
        wave = average(wave, (hlc - esa) / (.015 * deviation) if deviation else 0, 12)
        waves.append(wave)
        gain = average(gain, max(0, candle.close - before.close), 14, wilder=True)
        loss = average(loss, max(0, before.close - candle.close), 14, wilder=True)
        rsi = 100 * gain / (gain + loss) if gain + loss else 50
        rsis.append(rsi)
        rsi_average = average(rsi_average, rsi, 5)
        atr = average(atr, max(candle.high - candle.low, abs(candle.high - before.close),
                               abs(candle.low - before.close)), 14, wilder=True)
        up, down = candle.high - before.high, before.low - candle.low
        plus = average(plus, up if up > max(0, down) else 0, 14, wilder=True)
        minus = average(minus, down if down > max(0, up) else 0, 14, wilder=True)
        adx = average(adx, 100 * abs(plus - minus) / (plus + minus) if plus + minus else 0, 14, wilder=True)
        fast = average(fast, candle.close, 9)
        slow = average(slow, candle.close, 21)
        candle_range = max(candle.high - candle.low, 1e-12)
        flows.append(candle.volume * (2 * candle.close - candle.high - candle.low) / candle_range)
        if i < 20:
            continue
        recent = candles[i - 19:i + 1]
        volume = sum(row.volume for row in recent)
        old_flow = smooth_flow
        smooth_flow = average(smooth_flow, sum(flows[-20:]) / volume if volume else 0, 3)
        flow_up = old_flow is not None and smooth_flow > old_flow
        flow_down = old_flow is not None and smooth_flow < old_flow
        wave_signal = sum(waves[-3:]) / 3
        wt_up = wave > max(wave_signal, waves[-2])
        wt_down = wave < min(wave_signal, waves[-2])
        rel_volume = candle.volume * 20 / volume if volume else 0
        htf = regimes.get((candle.time - step) // higher_step * higher_step, 0)
        trend = 0
        if adx >= 20:
            if htf == 1 and fast > slow and candle.close > slow and plus > minus:
                trend = 1
            elif htf == -1 and fast < slow and candle.close < slow and minus > plus:
                trend = -1
        closes = [row.close for row in recent]
        center, sd = mean(closes), pstdev(closes)
        low_band, high_band = center - 2 * sd, center + 2 * sd
        prior = candles[i - 20:i]
        support, resistance = min(row.low for row in prior), max(row.high for row in prior)
        micro = (max(row.high for row in prior[-2:]), min(row.low for row in prior[-2:]))
        extremes, breaks = (candle.low, candle.high), (candle.high, candle.low)
        exhausted = (wave <= -55 and (rsi <= 35 or candle.low <= low_band or candle.low < support < candle.close),
                     wave >= 55 and (rsi >= 65 or candle.high >= high_band or candle.high > resistance > candle.close))

        for j, side in enumerate((1, -1)):
            neighborhood = candles[i - 4:i + 1]
            prices = [row.low if side > 0 else row.high for row in neighborhood]
            if all(side * prices[2] < side * level for k, level in enumerate(prices) if k != 2):
                last = last_pivot[j]
                pivot_rsi = rsis[i - 2]
                if last and side * (prices[2] - last[0]) < 0 and side * (pivot_rsi - last[1]) > 1:
                    divergence_bar[j] = i
                last_pivot[j] = (prices[2], pivot_rsi)
            if armed[j] and i - armed[j].bar > 18:
                armed[j] = None

        for j, side in enumerate((1, -1)):
            if exhausted[j] and not armed[j]:
                armed[j] = Setup(i, extremes[j], breaks[j], rsi)
                armed[1 - j] = None
            if armed[j] and side * (extremes[j] - armed[j].extreme) < 0:
                armed[j] = Setup(i, extremes[j], breaks[j], rsi)

        confirmed = []
        for j, side in enumerate((1, -1)):
            setup = armed[j]
            wt = (wt_up, wt_down)[j]
            flow = (flow_up, flow_down)[j]
            rsi_recovery = bool(setup and side * (rsi - rsi_average) > 0 and side * (rsi - setup.rsi) > 2)
            close_strength = candle.close - candle.low if side > 0 else candle.high - candle.close
            recent_div = divergence_bar[j] is not None and i - divergence_bar[j] <= 8
            inside_band = candle.close > low_band if side > 0 else candle.close < high_band
            score = sum((wt, rsi_recovery, flow, recent_div, close_strength / candle_range >= .65,
                         rel_volume >= 1, inside_band))
            countertrend = trend == -side
            confirmed.append(bool(setup and i > setup.bar and side * (candle.close - setup.extreme) >= atr * .40
                                  and side * (candle.close - setup.trigger) > 0 and side * (candle.close - micro[j]) > 0
                                  and wt and side * (candle.close - candle.open) > 0 and score >= 4 + countertrend
                                  and (not countertrend or rsi_recovery and flow)))
        yield candle.time, tuple(confirmed)
