#!/bin/bash
# Reference solution: the git-diff patch produced from a verified edit set (never a raw LLM diff).
set -euo pipefail
cd /app
git apply --whitespace=nowarn - <<'FORGEBENCH_PATCH_EOF'
diff --git a/src/click/testing.py b/src/click/testing.py
index 58696e9..cd07cbf 100644
--- a/src/click/testing.py
+++ b/src/click/testing.py
@@ -352,6 +352,7 @@ class CliRunner:
 
     charset: str
     env: cabc.Mapping[str, str | None]
+    persistent_env: dict[str, str]
     echo_stdin: bool
     catch_exceptions: bool
     capture: CaptureMode
@@ -363,6 +364,7 @@ class CliRunner:
         echo_stdin: bool = False,
         catch_exceptions: bool = True,
         capture: CaptureMode = "sys",
+        persistent_env: t.Optional[t.Dict[str, str]] = None,
     ) -> None:
         if capture not in {"sys", "fd"}:
             raise ValueError(
@@ -374,6 +376,7 @@ class CliRunner:
             )
         self.charset = charset
         self.env = env or {}
+        self.persistent_env = dict(persistent_env) if persistent_env is not None else {}
         self.echo_stdin = echo_stdin
         self.catch_exceptions = catch_exceptions
         self.capture = capture
@@ -389,7 +392,8 @@ class CliRunner:
         self, overrides: cabc.Mapping[str, str | None] | None = None
     ) -> cabc.Mapping[str, str | None]:
         """Returns the environment overrides for invoking a script."""
-        rv = dict(self.env)
+        rv = dict(self.persistent_env)
+        rv.update(self.env)
         if overrides:
             rv.update(overrides)
         return rv
FORGEBENCH_PATCH_EOF
echo "solution applied"
