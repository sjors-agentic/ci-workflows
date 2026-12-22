def compute(items, factor):
    result = []
    for index, item in enumerate(items):
        if item is None:
            continue
        value = item * factor + index
        if value % 2 == 0:
            result.append(value)
        else:
            result.append(value + 1)
    total = sum(result)
    return total, result
