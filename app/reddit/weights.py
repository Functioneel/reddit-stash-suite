"""Weighted down-filtering of multireddit posts by subreddit."""

from collections import defaultdict
from datetime import datetime


def _sort_key(post):
    value = post.get("posted_at")
    return value if isinstance(value, datetime) else datetime.min


def apply_subreddit_weights(posts, weights, limit):
    """Pick up to `limit` posts, weighting each subreddit by its configured multiplier.

    Candidate posts are sorted newest first. With weights {sub: 2} a subreddit gets roughly twice
    the share of the final result compared with an unweighted subreddit; weight 0 removes it.
    """
    if not posts or limit <= 0:
        return []
    weights = {str(key).lower(): float(value) for key, value in (weights or {}).items()}

    def weight_for(subreddit):
        try:
            return max(0.0, float(weights.get((subreddit or "").lower(), 1.0)))
        except (TypeError, ValueError):
            return 1.0

    if not weights or all(value == 1.0 for value in weights.values()):
        return list(posts[:limit])

    buckets = defaultdict(list)
    for post in posts:
        if weight_for(post.get("subreddit")) > 0:
            buckets[(post.get("subreddit") or "").lower()].append(post)
    if not buckets:
        return []

    weighted_total = sum(len(bucket) * weight_for(subreddit) for subreddit, bucket in buckets.items())
    if weighted_total <= 0:
        return []

    selected = []
    leftovers = []
    for subreddit, bucket in buckets.items():
        quota = int((len(bucket) * weight_for(subreddit) / weighted_total) * limit)
        quota = min(quota, len(bucket))
        selected.extend(bucket[:quota])
        leftovers.extend(bucket[quota:])

    remaining = limit - len(selected)
    if remaining > 0:
        leftovers.sort(key=_sort_key, reverse=True)
        selected.extend(leftovers[:remaining])

    selected.sort(key=_sort_key, reverse=True)
    return selected[:limit]
