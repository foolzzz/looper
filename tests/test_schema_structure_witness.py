"""The structure witness reads a constraint the same whether its AND/OR chains were nested or merged."""

import pytest

from tests.bridge_schema_support import flat_boolean

NESTED = "CHECK (((n IS NULL) OR (((n >= 1) AND (n <= 64)) AND (scope = 'role'::text))))"
MERGED = "CHECK (((n IS NULL) OR ((n >= 1) AND (n <= 64) AND (scope = 'role'::text))))"


@pytest.mark.parametrize("left, right", [
    (NESTED, MERGED),
    ("CHECK ((((a = 1) OR (b = 2)) OR (c = 3)))", "CHECK (((a = 1) OR (b = 2) OR (c = 3)))"),
    ("CHECK (((a = 1)))", "CHECK ((a = 1))"),
])
def test_equal_constraints_print_the_same(left, right):
    assert flat_boolean(left) == flat_boolean(right)


@pytest.mark.parametrize("left, right", [
    ("CHECK (((a = 1) AND ((b = 2) OR (c = 3))))", "CHECK ((((a = 1) AND (b = 2)) OR (c = 3)))"),
    ("CHECK (((a = 1) AND (b = 2)))", "CHECK (((a = 1) OR (b = 2)))"),
    ("CHECK ((x ~ '^(a|b)$'::text))", "CHECK ((x ~ '^(a|c)$'::text))"),
    ("CHECK ((x = 'a AND b'::text))", "CHECK ((x = 'a OR b'::text))"),
])
def test_different_constraints_stay_different(left, right):
    assert flat_boolean(left) != flat_boolean(right)
