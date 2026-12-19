"""Degradation: a sustained rise in packet loss, found by BCP on the loss.

A separate signal from persistent congestion (congestion.py): loss can come
from the radio, a faulty line, an overloaded router, not only from a queue
that stays full, so it gets its own detector and its own shading rather
than feeding Jitterbug's verdict.

Each probe cycle's loss (percent) is averaged into 15-minute bins, the bin
Jitterbug uses for its minimum RTT. Bayesian change-point detection runs on
that series as Jitterbug calls it (constant prior p = 1/(n+1), Student-t
likelihood, a change point where the probability exceeds 0.25), on the raw
percentages: the standardization Jitterbug 2.7.0 added before BCP is for
the minimum RTT and is not applied to loss.
The bins between two change points are one segment. A segment is degraded
when it lasts at least ``INFERENCE_DEGRADATION_MIN_MINUTES`` (30) and its
mean loss is at least ``INFERENCE_DEGRADATION_LOSS_PCT`` (2 %). With 10 pings
a cycle and 3 cycles a bin, a single lost ping reads 3.3 % in its bin: the
duration floor is what keeps one lost ping from being a degradation.
Adjacent degraded segments are reported as one. A segment's duration counts
the bins that have data, so a gap in the measurements is never degraded time.

The change-point call is Jitterbug's own (its BayesianChangePointDetector),
copied rather than imported: that class takes a minimum-RTT dataset, and
loss is not one. A change point at index i starts the new segment at bin i,
as in Jitterbug, so a segment can begin one bin early.

What a period carries besides its span and mean says how the loss was
spread inside it, without changing what is detected. A segment's mean
pools its bins, so one bin at 31 % among 13 clean ones reads as 3.5 hours
at 2.2 %, and a 15 % bin next to a clean one as 30 minutes at 7.5 %: the
span is BCP's segment, not the loss's duration. ``lossy_bins`` counts the
period's bins with any loss, ``peak_pct`` is its highest bin and
``peak_start`` that bin's start (the earliest, on a tie). A period whose
loss fell in a single bin is a ``burst`` (1, else 0), merged or not; with
a loss floor above 0 every merged segment had loss, so a merged period has
two lossy bins at least. On the reference Pi
each of the periods read as a short burst on one destination between
2026-10-13 and 2026-11-09 had exactly one lossy bin, and the gateway's
longer ones had five or more, so no looser rule was needed.
"""

from __future__ import annotations

import os

import numpy as np
import pandas as pd

BIN_S = 900
CP_THRESHOLD = 0.25          # Jitterbug's default for BCP
DEFAULT_MIN_MINUTES = 30
DEFAULT_LOSS_PCT = 2.0
MIN_BINS = 8                 # fewer than two hours of bins: nothing to segment


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


def min_minutes() -> float:
    return _env_float("INFERENCE_DEGRADATION_MIN_MINUTES", DEFAULT_MIN_MINUTES)


def loss_pct() -> float:
    return _env_float("INFERENCE_DEGRADATION_LOSS_PCT", DEFAULT_LOSS_PCT)


def bcp_probabilities(values: np.ndarray) -> np.ndarray:
    """Change-point probability per index, as Jitterbug computes it."""
    import bayesian_changepoint_detection.bayesian_models as bm
    import bayesian_changepoint_detection.offline_likelihoods as ol
    import bayesian_changepoint_detection.priors as pr

    n = len(values)
    log_marginals = bm.offline_changepoint_marginals(
        values.astype(float),
        lambda k: float(pr.const_prior(k, p=1 / (n + 1))),
        ol.StudentT(device="cpu"),
        device="cpu",
    )
    if hasattr(log_marginals, "detach"):
        log_marginals = log_marginals.detach().cpu().numpy()
    return np.exp(log_marginals)


def bins(loss: pd.DataFrame) -> pd.Series:
    """Mean loss percent per 15-minute bin, indexed by the bin's start."""
    if loss.empty:
        return pd.Series(dtype=float)
    keyed = loss.assign(bin=(loss["epoch"] // BIN_S) * BIN_S)
    return keyed.groupby("bin")["loss_pct"].mean().sort_index()


def detect(loss: pd.DataFrame, probabilities=bcp_probabilities) -> dict:
    """Degraded periods of one target from its per-cycle loss.

    Returns ``{"periods": [...], "change_points": n, "segments": n}``; each
    period has ``start``/``end`` (epoch s), ``mean_loss_pct`` and ``bins``,
    and how its loss was spread: ``lossy_bins``, ``peak_pct``,
    ``peak_start`` and ``burst`` (module docstring).
    The first segment starts where the window starts, so its true start is
    unknown: it is reported with ``truncated`` set."""
    series = bins(loss)
    if len(series) < MIN_BINS or float(series.max()) <= 0.0:
        return {"periods": [], "change_points": 0, "segments": 1 if len(series) else 0}
    values = series.to_numpy(dtype=float)
    prob = probabilities(values)
    cuts = [int(i) for i in np.where(np.asarray(prob)[: len(values)] > CP_THRESHOLD)[0] if i > 0]
    edges = [0, *sorted(set(cuts)), len(values)]
    floor_s, floor_pct = min_minutes() * 60, loss_pct()
    segments, periods = [], []
    for a, b in zip(edges, edges[1:]):
        if b <= a:
            continue
        start = int(series.index[a])
        end = int(series.index[b - 1]) + BIN_S
        mean = float(values[a:b].mean())
        top = a + int(np.argmax(values[a:b]))
        spread = {"lossy_bins": int((values[a:b] > 0).sum()), "peak_pct": float(values[top]),
                  "peak_start": int(series.index[top])}
        segments.append((start, end, mean, b - a, spread))
    for i, (start, end, mean, n, spread) in enumerate(segments):
        # Bins with data, not the span: a gap in the data is not degraded time.
        if n * BIN_S < floor_s or mean < floor_pct:
            continue
        if periods and periods[-1]["end"] == start:
            prev = periods[-1]
            total = prev["bins"] + n
            prev["mean_loss_pct"] = (prev["mean_loss_pct"] * prev["bins"] + mean * n) / total
            prev["bins"], prev["end"] = total, end
            prev["lossy_bins"] += spread["lossy_bins"]
            # The earlier peak stays on a tie, as inside a segment.
            if spread["peak_pct"] > prev["peak_pct"]:
                prev["peak_pct"], prev["peak_start"] = spread["peak_pct"], spread["peak_start"]
            prev["burst"] = int(prev["lossy_bins"] == 1)
            continue
        periods.append({"start": start, "end": end, "mean_loss_pct": mean, "bins": n,
                        **spread, "burst": int(spread["lossy_bins"] == 1),
                        "truncated": i == 0})
    return {"periods": periods, "change_points": len(segments) - 1, "segments": len(segments)}
