"""Comparison policy shared by the evidence backends."""

ORDER_OPS = frozenset(("<", "<=", ">", ">="))


def uses_numeric_order(predicate, ordering_modes):
    """EQ/IQ always compare text; only ordering predicates can use floats."""
    return predicate.op in ORDER_OPS and all(
        ordering_modes.get(operand.column) == "numeric" if operand.kind == "column"
        else isinstance(operand.value, (int, float)) and not isinstance(operand.value, bool)
        for operand in (predicate.left, predicate.right)
    )
