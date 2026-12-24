"""Each device sends a wrapping 8-bit sequence number. The first sample for each device
is accepted. Later samples are accepted only if 1 to 127 steps forward in the ring.
Duplicate or late samples never advance the saved sequence. Return (position, reading)
pairs in arrival order."""


def collect(samples):
    last = {}
    accepted = []
    for position, (device, number, reading) in enumerate(samples):
        previous = last.get(device)
        if previous is not None:
            distance = (number - previous) % 255
            if not 0 < distance < 128:
                continue
        last[device] = number
        accepted.append((position, reading))
    return accepted
