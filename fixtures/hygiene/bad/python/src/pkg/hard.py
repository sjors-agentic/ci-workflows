def hard(xs, ys):
    total = 0
    for x in xs:
        if x > 0:
            for y in ys:
                if y > 0:
                    if x > y:
                        total += 1
                    elif x < y:
                        total -= 1
                    else:
                        while total:
                            total -= 1
                else:
                    total += 2
        elif x < -5 and ys:
            total += 3
    return total
