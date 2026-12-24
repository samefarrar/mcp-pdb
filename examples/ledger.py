"""Inventory reservations. Event IDs are unique per warehouse. Replays have no effect."""


def reserve(events):
    stock = {}
    seen = set()
    for event in events:
        warehouse, item, request, count = event
        if request in seen:
            continue
        seen.add(request)
        key = (warehouse, item)
        stock[key] = stock.get(key, 0) + count
    return stock
