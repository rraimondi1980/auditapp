from app.diff.normalize import fingerprint, normalize_text, normalize_vendor


def test_month_and_seat_noise_gives_identical_fingerprints():
    a = fingerprint(None, "Microsoft 365 Business Premium (23 users) Dec 2026")
    b = fingerprint(None, "Microsoft 365 Business Premium (25 users) Jan 2027")
    assert a == b == "desc:microsoft 365 business premium"


def test_other_seat_words_and_date_formats():
    variants = [
        "Zoom Workplace Pro - 12 licenses - 11/01/2026",
        "Zoom Workplace Pro - 14 licences - 12/01/2026",
        "Zoom Workplace Pro - 1 license - 2026-12-01",
        "Zoom Workplace Pro - 9 seats - December 1st 2026",
    ]
    fps = {fingerprint(None, v) for v in variants}
    assert fps == {"desc:zoom workplace pro"}


def test_device_and_endpoint_counts_are_noise():
    assert normalize_text("Kaseya VSA 40 endpoints Nov 2026") == "kaseya vsa"
    assert normalize_text("Datto Backup 3 devices October 2026") == "datto backup"
    assert normalize_text("Exchange Online 18 mailboxes") == "exchange online"


def test_product_numbers_are_kept():
    # "365" is part of the product name, not a year or a count.
    assert normalize_text("Microsoft 365 E3") == "microsoft 365 e3"


def test_sku_wins_over_description():
    a = fingerprint("CFQ7TTC0LDPB", "Microsoft 365 Business Premium (23 users)")
    b = fingerprint("cfq7-ttc0-ldpb", "Something completely different")
    assert a == b == "sku:cfq7ttc0ldpb"


def test_blank_sku_falls_back_to_description():
    assert fingerprint("  ", "Adobe Acrobat Pro") == "desc:adobe acrobat pro"
    assert fingerprint(None, "Adobe Acrobat Pro") == "desc:adobe acrobat pro"


def test_normalize_vendor_strips_suffixes_and_punctuation():
    assert normalize_vendor("Microsoft Corporation") == "microsoft"
    assert normalize_vendor("Adobe, Inc.") == "adobe"
    assert normalize_vendor("Clio LLC") == "clio"
    assert normalize_vendor("Zoom Video Communications, Inc.") == "zoom video communications"
