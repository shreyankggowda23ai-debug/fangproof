"""Safe division: handles divide-by-zero by returning None."""


def divide(a, b):
    if b == 0:
        return None
    return a / b
