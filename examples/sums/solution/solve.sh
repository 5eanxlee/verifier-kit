#!/bin/sh
cat > /app/sums.py <<'PY'
def row_sums(rows):
    """The sum of each row of numbers."""
    return [sum(row) for row in rows]
PY
