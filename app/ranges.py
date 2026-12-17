def compact_ranges(indices: list[int]) -> str:
    """Turn [0,1,2,5,7,8] into '0-2,5,7-8'."""
    if not indices:
        return ""
    indices = sorted(set(indices))
    out = []
    start = prev = indices[0]
    for n in indices[1:]:
        if n == prev + 1:
            prev = n
            continue
        out.append(f"{start}-{prev}" if start != prev else f"{start}")
        start = prev = n
    out.append(f"{start}-{prev}" if start != prev else f"{start}")
    return ",".join(out)
