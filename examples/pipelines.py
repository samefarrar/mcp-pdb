"""Three deliberately failing jobs. Select one explicitly with pytest or debug_failure."""

from batch import load_batch
from correlate import durations
from ledger import reserve
from reading import collect


def test_ledger():
    totals = load_batch()
    events = []
    for index, units in enumerate(totals):
        warehouse = "east" if index % 2 == 0 else "west"
        request = index // 2
        events.append((warehouse, request % 16, request, units))
    stock = reserve(events + events[:100])
    expected = sum(totals)
    actual = sum(stock.values())
    if actual != expected:
        raise ValueError("Reserved units do not reconcile")


def test_correlate():
    totals = load_batch()
    rows = []
    expected = []
    for index, total in enumerate(totals):
        start = index * 100
        duration = 5 + total % 40
        rows.extend([(start, index, 0, "open"), (start + duration, index, 0, "close")])
        expected.append(duration)
        if total % 13 == 0:
            rows.extend([(start + 3, index, 0, "open"), (start + duration + 3, index, 0, "close")])
            expected.append(duration)
    actual = durations(sorted(rows))
    if actual != expected:
        raise ValueError("Incorrect elapsed ticks")


def test_reading():
    totals = load_batch()
    # Each device transmits consecutive samples. Its counter wraps after 255.
    samples = [(i % 8, (i // 8) % 256, total) for i, total in enumerate(totals)]
    output = collect(samples)
    expected = len(samples)
    actual = len(output)
    if actual != expected:
        raise ValueError("Samples lost during ingestion")
