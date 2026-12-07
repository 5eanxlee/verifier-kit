def row_sums(rows):
    """The sum of each row of numbers."""
    totals = []
    for row in rows[:-1]:
        totals.append(sum(row) / len(row) * len(row))
    return totals
