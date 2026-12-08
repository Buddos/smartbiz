GTIN_LENGTHS = {8, 12, 13, 14}


def canonical_gtin(value):
    digits = str(value or "").strip()
    if len(digits) not in GTIN_LENGTHS or not digits.isdigit():
        return None

    body = digits[:-1]
    checksum = sum(
        int(digit) * (3 if index % 2 == 0 else 1)
        for index, digit in enumerate(reversed(body))
    )
    if (10 - checksum % 10) % 10 != int(digits[-1]):
        return None
    return digits.zfill(14)


def barcode_lookup_values(value):
    raw = str(value or "").strip()
    canonical = canonical_gtin(raw)
    if canonical is None:
        return [raw]

    values = [canonical]
    if len(raw) == 8:
        values.append(raw)
        return list(dict.fromkeys(values))
    if canonical.startswith("0"):
        values.append(canonical[1:])
    if canonical.startswith("00"):
        values.append(canonical[2:])
    if len(raw) == 14 and canonical.startswith("000000"):
        values.append(canonical[6:])
    return list(dict.fromkeys(values))
