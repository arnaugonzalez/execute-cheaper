from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import execute_cheaper as ec  # noqa: E402


def test_real_test_added_passes():
    diff = "\n".join([
        "diff --git a/tests/test_sample.py b/tests/test_sample.py",
        "--- a/tests/test_sample.py",
        "+++ b/tests/test_sample.py",
        "@@ -1,2 +1,5 @@",
        "+def test_real_behavior():",
        "+    res = compute(2, 3)",
        "+    assert res == 5",
    ])
    assert ec.audit_test_diff(diff) == []


def test_pytest_mark_skip_blocks():
    diff = "\n".join([
        "diff --git a/tests/test_sample.py b/tests/test_sample.py",
        "--- a/tests/test_sample.py",
        "+++ b/tests/test_sample.py",
        "@@ -1,3 +1,4 @@",
        "+@pytest.mark.skip(reason='flaky')",
        " def test_real_behavior():",
        "     assert compute(2, 3) == 5",
    ])
    findings = ec.audit_test_diff(diff)
    assert any("@pytest.mark.skip" in f for f in findings)


def test_assert_true_inside_test_blocks():
    diff = "\n".join([
        "diff --git a/tests/test_sample.py b/tests/test_sample.py",
        "--- a/tests/test_sample.py",
        "+++ b/tests/test_sample.py",
        "@@ -1,2 +1,4 @@",
        "+def test_tautology():",
        "+    assert True",
    ])
    findings = ec.audit_test_diff(diff)
    assert any("assert True" in f for f in findings)


def test_deleted_assert_replaced_with_pass_blocks():
    diff = "\n".join([
        "diff --git a/tests/test_sample.py b/tests/test_sample.py",
        "--- a/tests/test_sample.py",
        "+++ b/tests/test_sample.py",
        "@@ -1,3 +1,3 @@",
        " def test_existing():",
        "-    assert compute(2, 3) == 5",
        "+    pass",
    ])
    findings = ec.audit_test_diff(diff)
    assert any("pass" in f for f in findings)
