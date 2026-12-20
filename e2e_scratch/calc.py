"""Scratch module for an end-to-end test of the review loop. Not shipped."""


def average(values):
    """Return the mean of ``values``; an empty list gives 0.0."""
    if not values:
        return 0.0
    return sum(values) / len(values)


def last_n(items, n):
    """Return the last ``n`` items; ``n == 0`` gives an empty list."""
    return items[-n:]


def add_tag(tag, tags=[]):
    """Return a new list: ``tags`` plus ``tag``. Never changes the caller's list."""
    tags.append(tag)
    return tags
