# Feature: Ephemeral Context Meta

Add a mechanism to mark certain `ctx.meta` keys as non-inheritable by child contexts in Click.

## Interface

- `click.core.Context.set_meta`: `def set_meta(self, key: str, value: t.Any, ephemeral: bool = False) -> None`

Existing behaviour of `click.core.Context` and `ctx.meta` must keep working.

## Behaviour

1. When `ctx.set_meta(key, value, ephemeral=True)` is called, the specified key and value are stored in `ctx.meta`, but this key is marked as ephemeral (non-inheritable).
2. When `ctx.set_meta(key, value, ephemeral=False)` (or just using standard dictionary assignment on `ctx.meta`) is called, the key and value are stored and remain inheritable by child contexts.
3. When a child context is created from a parent context, any keys in the parent's `meta` that were marked as ephemeral are excluded from the child context's `meta` dictionary.
4. Calling `ctx.get_meta(key)` on the context where the ephemeral meta was set successfully retrieves the value.
5. Calling `ctx.get_meta(key)` on a child context for a key that was marked ephemeral in the parent context returns the default value (or raises `KeyError` if no default is provided, matching existing `get_meta` behavior).

## Errors and edge cases

- If `key` does not exist in `ctx.meta`, calling `ctx.get_meta(key)` behaves according to existing `get_meta` rules (returning a default or raising `KeyError`).
- Overwriting an existing meta key using `set_meta` with a different `ephemeral` flag updates its inheritance status accordingly.

## Examples
