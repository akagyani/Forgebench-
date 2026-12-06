#!/bin/bash
# Reference solution: the git-diff patch produced from a verified edit set (never a raw LLM diff).
set -euo pipefail
cd /app
git apply --whitespace=nowarn - <<'FORGEBENCH_PATCH_EOF'
diff --git a/src/click/types.py b/src/click/types.py
index b6e98a9..c910a93 100644
--- a/src/click/types.py
+++ b/src/click/types.py
@@ -301,6 +301,52 @@ class UnprocessedParamType(ParamType[t.Any]):
         return "UNPROCESSED"
 
 
+class MaskedString(ParamType[str]):
+    name = "masked string"
+
+    def __init__(self, mask: str) -> None:
+        self.mask = mask
+
+    def convert(
+        self, value: t.Any, param: Parameter | None, ctx: Context | None
+    ) -> str:
+        val = str(value)
+        if len(val) != len(self.mask):
+            self.fail(
+                _("{value!r} does not match mask {mask!r}.").format(
+                    value=val, mask=self.mask
+                ),
+                param,
+                ctx,
+            )
+        for c, m in zip(val, self.mask):
+            if m == "A" and not c.isalpha():
+                self.fail(
+                    _("{value!r} does not match mask {mask!r}.").format(
+                        value=val, mask=self.mask
+                    ),
+                    param,
+                    ctx,
+                )
+            elif m == "9" and not c.isdigit():
+                self.fail(
+                    _("{value!r} does not match mask {mask!r}.").format(
+                        value=val, mask=self.mask
+                    ),
+                    param,
+                    ctx,
+                )
+            elif m != "A" and m != "9" and c != m:
+                self.fail(
+                    _("{value!r} does not match mask {mask!r}.").format(
+                        value=val, mask=self.mask
+                    ),
+                    param,
+                    ctx,
+                )
+        return val
+
+
 class StringParamType(ParamType[str]):
     name = "text"
 
FORGEBENCH_PATCH_EOF
echo "solution applied"
