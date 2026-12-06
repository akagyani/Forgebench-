#!/bin/bash
# Reference solution: the git-diff patch produced from a verified edit set (never a raw LLM diff).
set -euo pipefail
cd /app
git apply --whitespace=nowarn - <<'FORGEBENCH_PATCH_EOF'
diff --git a/src/click/core.py b/src/click/core.py
index e4b6b57..1e5d102 100644
--- a/src/click/core.py
+++ b/src/click/core.py
@@ -323,6 +323,7 @@ class Context:
     _opt_prefixes: set[str]
     obj: t.Any
     _meta: dict[str, t.Any]
+    _ephemeral_meta: set[str]
     default_map: cabc.MutableMapping[str, t.Any] | None
     invoked_subcommand: str | None
     terminal_width: int | None
@@ -385,7 +386,10 @@ class Context:
 
         #: the user object stored.
         self.obj = obj
-        self._meta = getattr(parent, "meta", {})
+        parent_meta = getattr(parent, "meta", {}) if parent is not None else {}
+        parent_ephemeral = getattr(parent, "_ephemeral_meta", set()) if parent is not None else set()
+        self._meta = {k: v for k, v in parent_meta.items() if k not in parent_ephemeral}
+        self._ephemeral_meta = set()
 
         #: A dictionary (-like object) with defaults for parameters.
         if (
@@ -607,6 +611,22 @@ class Context:
             if not cleanup:
                 self._depth -= 1
 
+    def set_meta(self, key: str, value: t.Any, ephemeral: bool = False) -> None:
+        """Set a meta key, optionally marking it as ephemeral (non-inheritable)."""
+        self._meta[key] = value
+        if ephemeral:
+            self._ephemeral_meta.add(key)
+        else:
+            self._ephemeral_meta.discard(key)
+
+    def get_meta(self, key: str, default: t.Any = UNSET) -> t.Any:
+        """Get a meta key value, returning default or raising KeyError if missing."""
+        if key in self._meta:
+            return self._meta[key]
+        if default is not UNSET:
+            return default
+        raise KeyError(key)
+
     @property
     def meta(self) -> dict[str, t.Any]:
         """This is a dictionary which is shared with all the contexts
FORGEBENCH_PATCH_EOF
echo "solution applied"
