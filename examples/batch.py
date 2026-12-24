"""Aggregate a repeatable stream of synthetic measurements into 4,096 buckets."""

import random

RECORDS = 30_000_000


def load_batch():
    rng = random.Random(4927)
    totals = [0] * 4096
    for _ in range(RECORDS):
        totals[rng.randrange(len(totals))] += rng.randrange(1, 100)
    return totals
