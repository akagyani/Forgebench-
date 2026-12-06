# Feature: Help Option Groups

## Summary

Allow developers to organize command-line options into named sections within the generated `--help` output by specifying a `help_group` string on individual options. All existing Click functionality and formatting must remain fully functional.

## Interface

- MODIFY `click.core.Option` constructor:
