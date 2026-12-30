"""Source coverage with missing attribution. No text, DB or model access.

Numbers describe coverage of distinct facts under a sharing rule. They carry
no probabilistic meaning. The caller sweeps reliability levels separately.
"""
import math


MAX_SOURCES = 32
# Every term in a layer is 1 / degree. Compare the integer numerators
# exactly, so group and row order cannot change which destinations tie.
_UNIT = math.lcm(*range(1, MAX_SOURCES + 1))
_INV = (0,) + tuple(_UNIT // d for d in range(1, MAX_SOURCES + 1))
_DROP = (0,) + tuple(_INV[d] - _INV[d + 1] for d in range(1, MAX_SOURCES))


def _growth_floor(rows, degree, shared, outside, budget, coarse, upper):
    """Relax the growth of the other origins as a fractional knapsack.

    Fix a possible largest final origin A of size h. Its union with the
    uncertain facts U contributes at least |A ∪ U| / h. Each other fact c
    has known maximum degree d, with final maximum D no greater than h or
    its reachable ceiling. Charge (D-d)/d to a carrier that realizes D.
    That carrier starts with s <= d facts, and is charged by at most s
    such facts. Its total charge cannot exceed its actual growth.

    Relax the steps d→d+1→… to fractional steps. A step j→j+1 costs 1/d
    for a saving 1/j - 1/(j+1). Rates decrease along each chain, so one
    descending sort gives the largest affordable saving in the relaxation.
    This remains conservative when some carriers grow together. Crucially
    d counts ALL facts in a carrier, including those also present at A.
    """
    if coarse >= upper:
        return coarse
    seen = set()
    distinct = len(shared) + len(outside)
    base = [(c, degree[c], last) for c, last in outside.items()]
    best = upper
    for group, rest, _, _ in rows:
        size = len(rest) + len(shared)
        if distinct * _INV[size] >= best:
            continue
        facts = tuple(sorted((d, end) for c, d, end in base if c not in rest))
        key = (len(group), size, facts)
        if key in seen:
            continue
        seen.add(key)
        for h in range(size, len(group) - 1, -1):
            if distinct * _INV[h] >= best:
                break
            left = (budget - (h - len(group))) * _UNIT
            result = size * _INV[h]
            steps = []
            for d, end in facts:
                result += _INV[min(d, h)]
                for j in range(d, min(end, h)):
                    steps.append((d * _DROP[j], _INV[d]))
            for rate, cost in sorted(steps, reverse=True):
                if not left:
                    break
                used = min(cost, left)
                # The minimum in the discrete problem is an integer in _UNIT
                # units. Only the last step can be fractional; round loss down.
                result -= rate * used // _UNIT
                left -= used
            best = min(best, result)
            if best <= coarse:
                return coarse
    return best


def _exact_sparse(groups, counts, shared, lower, upper):
    """Minimize the total over the remaining incidence choices.

    A carrier contained in another one can send all its additions to the
    larger one. That union reaches at least the same degree for every fact.
    Distinct singleton carriers not named by any pending observation are
    interchangeable. Keep their multiplicity, try a single representative.

    Each pending type can occupy as many different carriers as possible:
    adding an incidence of an existing fact never increases the objective.
    """
    from itertools import combinations

    todo = sorted(shared, key=counts.get)
    pool = set(map(frozenset, groups))
    rows = [s for s in pool if not any(s < t for t in pool)]
    best = upper

    def search(level):
        nonlocal best
        if level == len(todo):
            seen = set()
            total = 0
            for s in sorted(rows, key=len, reverse=True):
                total += len(s - seen) * _INV[len(s)]
                if total >= best:
                    return
                seen.update(s)
            best = total
            return
        c = todo[level]
        general, single = [], []
        for i, s in enumerate(rows):
            if c not in s:
                (single if len(s) == 1 and s.isdisjoint(shared) else general).append(i)
        k = min(counts[c], len(general) + len(single))
        for n in range(max(0, k - len(single)), min(k, len(general)) + 1):
            tail = tuple(single[:k - n])
            for choice in combinations(general, n):
                change = [(i, rows[i]) for i in choice + tail]
                for i, s in change:
                    rows[i] = s.union((c,))
                search(level + 1)
                for i, s in change:
                    rows[i] = s
                if best <= lower:
                    return

    search(0)
    return best


def split_floor(groups, counts, *, pooled_units=None):
    """Lower bound for any scatter of missing origins, keeping known ones fixed.

    groups holds the distinct facts at each nonempty identified origin.
    counts counts *observations* without attribution per fact. New unknown-only
    origins may be merged into a known origin without increasing the total.

    First combine three bounds (envelope, charge, largest origin) and
    condition on one copy of each shared fact. Then tighten with the growth
    relaxation if that bound does not already attain the pooled value.
    """
    if not groups:
        return 1.0 if counts else 0.0
    degree = {}
    for group in groups:
        for fact in group:
            degree[fact] = max(degree.get(fact, 0), len(group))

    # An unseen singleton cannot lower coverage: adding it to an origin of
    # degree d costs the d old terms at most d*(1/d-1/(d+1)) and adds 1/(d+1).
    shared = {c for c, n in counts.items() if n > 1 or c in degree}
    if not shared:
        return sum(_INV[d] for d in degree.values()) / _UNIT

    # Cap every touched fact at half a unit. One new incidence at a nonempty
    # origin costs the other terms at most 1/(d+1), and the added fact at
    # most 1/2 - 1/(d+1). Its total charge cannot exceed half a unit.
    capped = {c: max(d, 2) if c in counts else d for c, d in degree.items()}
    charge = (sum(_INV[d] for d in capped.values())
              + (sum(c not in degree for c in counts) - sum(counts.values())) * _INV[2])
    outside = {}
    peak = 0
    rows = []
    for group in groups:
        d = len(group)
        rest = group - shared
        size = len(rest) + len(shared)
        for c in rest:
            outside[c] = max(size, outside.get(c, 0))
        peak = max(peak, size)
        # Only facts whose largest current carrier has degree d can lose
        # mass when this particular carrier grows from d to d+1.
        loss = sum(capped[c] == d for c in group) * _DROP[d]
        rows.append((group, rest, charge + _INV[2] - loss, _INV[d + 1]))

    # Possible carriers bound each denominator from above. In any actual
    # assignment the facts at a maximum-degree origin sum to exactly one.
    # Take the stronger lower bound outside each possible such origin.
    common = len(shared) * _INV[peak]
    envelope = sum(_INV[d] for d in outside.values()) + common
    best = min(max(charge + _UNIT - sum(_INV[capped[c]] for c in group),
                   envelope + _UNIT - common - sum(_INV[outside[c]] for c in rest))
               for group, rest, _, _ in rows)

    for fact, n in counts.items():
        new = fact not in degree
        if n == 1 and new:
            continue
        # Fix one unknown observation at a possible origin. When the last
        # unknown copy disappears, its previous universal reach is lost.
        # Otherwise the envelope is unchanged by the new incidence.
        start = envelope
        if n == 1:
            remaining = len(shared) - 1
            ranks = {}
            top = anchor = 0
            for group, rest, _, _ in rows:
                d = len(rest) + remaining + (fact in group)
                if fact in group:
                    anchor = max(anchor, d)
                top = max(top, d)
                for c in rest:
                    ranks[c] = max(d, ranks.get(c, 0))
            start = sum(_INV[d] for d in ranks.values()) + remaining * _INV[top] + _INV[anchor]

        # Assigning to an existing carrier changes no incidence. Without
        # one, the number of origins is a trivial ceiling for the minimum.
        old = _INV[capped.get(fact, 2)]
        if new:
            worst = len(groups) * _UNIT
        else:
            rebate = _INV[2] if n == 1 and degree[fact] == 1 else 0
            worst = max(start, charge + _INV[2] + rebate)
        if worst <= best:
            continue
        for group, rest, left, next_mass in rows:
            if fact in group:
                continue
            charged = left - max(0, old - next_mass)
            bound = envelope
            if n == 1:
                d = len(rest) + remaining
                affected = sum(ranks[c] == d for c in rest) + (remaining if d == top else 0)
                delta = min(0, _INV[d + 1] - _INV[anchor])
                bound = start - affected * _DROP[d] + delta
            worst = min(worst, max(charged, bound))
            if worst <= best:
                break
        best = max(best, worst)
    upper = pooled_units if pooled_units is not None else len(groups) * _UNIT
    budget = sum(counts[c] for c in shared)
    answer = _growth_floor(rows, degree, shared, outside, budget, best, upper)
    # Use exact search only in a downward-closed region. A clone can only
    # leave that region, never promote a loose estimate to an exact one.
    # With <=32 rows, non-singleton origins cost at least two rows apiece.
    # One type uses combinations only. Three placements use <=17 branches
    # each after grouping the indistinguishable singletons above.
    if answer < upper and (budget <= 3 or len(shared) == 1):
        answer = _exact_sparse(groups, counts, shared, answer, upper)
    return answer / _UNIT


def pooled_layer(claims, origins, active, unknown):
    """Per-row weights under a shared unknown pool and a separate split floor.

    Compute changes in the total first, distribute weights only for minimizers.
    A tied destination gets equal weight, then each origin and each copy within
    that origin split their shares. Mixed known/unknown layers only.
    """
    known, carriers = {}, {}
    for i in active:
        c, s = claims[i], origins[i]
        if s != unknown:
            known.setdefault(s, set()).add(c)
        carriers.setdefault(c, {}).setdefault(s, []).append(i)
    counts = {c: len(row[unknown]) for c, row in carriers.items() if unknown in row}
    touched = set(counts)
    degree = {c: max((len(known[s]) for s in row if s != unknown), default=0)
              for c, row in carriers.items()}
    changes, sizes = {}, {}
    for s, group in known.items():
        cover = group | touched
        d = sizes[s] = len(cover)
        changes[s] = sum(_INV[d] - _INV[degree[c]] for c in cover if degree[c] < d)
    lowest = min(changes.values())
    tied = [s for s, delta in changes.items() if delta == lowest]
    n = len(tied)
    out = [0.0] * len(claims)
    for c, row in carriers.items():
        missing = counts.get(c, 0)
        k = len(row) - bool(missing)
        d = degree[c]
        if not missing:
            shares = [1 / (max(d, sizes[t]) * k) if t in row else 1 / (d * k) for t in tied]
            for ids in row.values():
                value = math.fsum(x / len(ids) for x in shares) / n
                for i in ids:
                    out[i] = value
            continue
        shares = [(t, 1 / (max(d, sizes[t]) * (k + (t not in row)))) for t in tied]
        for s, ids in row.items():
            m = len(ids)
            if s == unknown:
                value = math.fsum(x / (missing + len(row.get(t, ()))) for t, x in shares) / n
            else:
                value = math.fsum(x / (m + missing if t == s else m) for t, x in shares) / n
            for i in ids:
                out[i] = value
    units = sum(_INV[d] for d in degree.values()) + lowest
    return out, split_floor(list(known.values()), counts, pooled_units=units)
