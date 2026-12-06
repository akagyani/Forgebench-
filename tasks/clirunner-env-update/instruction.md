# Feature: CliRunner Persistent Env

## Summary
Enhance `click.testing.CliRunner` to support a persistent environment mapping that retains environment variables across multiple `invoke` calls on the same runner instance, while supporting per-runner defaults, runner-level `env` overrides, and per-invocation `env` overrides. Existing behavior of `CliRunner` and its existing parameters must keep working.

## Interface
