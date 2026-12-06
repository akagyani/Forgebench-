#!/bin/bash
# Reference solution: the git-diff patch produced from a verified edit set (never a raw LLM diff).
set -euo pipefail
cd /app
git apply --whitespace=nowarn - <<'FORGEBENCH_PATCH_EOF'
diff --git a/src/click/core.py b/src/click/core.py
index e4b6b57..168a244 100644
--- a/src/click/core.py
+++ b/src/click/core.py
@@ -1295,15 +1295,28 @@ class Command:
 
     def format_options(self, ctx: Context, formatter: HelpFormatter) -> None:
         """Writes all the options into the formatter if they exist."""
-        opts = []
+        opts_default = []
+        groups: dict[str, list[tuple[str, str]]] = {}
+        group_order = []
         for param in self.get_params(ctx):
             rv = param.get_help_record(ctx)
             if rv is not None and not isinstance(param, Argument):
-                opts.append(rv)
+                if isinstance(param, Option) and param.help_group:
+                    hg = param.help_group
+                    if hg not in groups:
+                        groups[hg] = []
+                        group_order.append(hg)
+                    groups[hg].append(rv)
+                else:
+                    opts_default.append(rv)
 
-        if opts:
+        if opts_default:
             with formatter.section(_("Options")):
-                formatter.write_dl(opts)
+                formatter.write_dl(opts_default)
+
+        for hg in group_order:
+            with formatter.section(hg):
+                formatter.write_dl(groups[hg])
 
     def format_arguments(self, ctx: Context, formatter: HelpFormatter) -> None:
         """Writes all arguments into the formatter, if at least one is documented.
@@ -2889,6 +2902,8 @@ class Parameter(ABC):
 
 
 class Option(Parameter):
+    help_group: str | None
+
     """Options are usually optional values on the command line and
     have some extra features that arguments don't have.
 
@@ -2999,6 +3014,7 @@ class Option(Parameter):
         show_choices: bool = True,
         show_envvar: bool = False,
         deprecated: bool | str = False,
+        help_group: str | None = None,
         **attrs: t.Any,
     ) -> None:
         super().__init__(
@@ -3053,6 +3069,7 @@ class Option(Parameter):
         self.show_default = show_default
         self.show_choices = show_choices
         self.show_envvar = show_envvar
+        self.help_group = help_group
 
         # Phase 5: validate. Raises on illegal kwarg combinations.
         self._validate(prompt, deprecated)
FORGEBENCH_PATCH_EOF
echo "solution applied"
