# Feature: Masked String ParamType

## Summary
Implement a new `click.types.MaskedString` parameter type that validates input strings against a fixed-length character mask without utilizing regular expressions, while providing specific error feedback when mask violations occur.

## Interface
- Add `click.types.MaskedString`: `def __init__(self, mask: str)`
