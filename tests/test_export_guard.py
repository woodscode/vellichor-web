"""Covers convert._claim_export_dir — the guard on the shared Audiobookshelf
library. convert.py can't be imported here (numpy/kokoro absent), so the real
function source is lifted out of the file with ast and exec'd against stubs.
"""
import ast
import os
import shutil
import sys
import tempfile

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "app", "convert.py")
source = open(SRC).read()
tree = ast.parse(source)
fn = next((n for n in tree.body
           if isinstance(n, ast.FunctionDef) and n.name == "_claim_export_dir"), None)
assert fn is not None, "_claim_export_dir not found in convert.py"

ns = {"os": os, "EXPORT_MARK": ".vellichor-owner", "_chown": lambda p: None}
exec(compile(ast.Module(body=[fn], type_ignores=[]), SRC, "exec"), ns)
claim = ns["_claim_export_dir"]

LIB = tempfile.mkdtemp(prefix="vellichor-lib-")
fails = 0


def check(label, cond):
    global fails
    print(("  ok   " if cond else "  FAIL ") + label)
    if not cond:
        fails += 1


print("=== shared Audiobookshelf library ===")

d = os.path.join(LIB, "Vellichor", "The Dragon")
check("a fresh folder is claimable", claim(d, "admin") is True)
check("the owner marker is written",
      open(os.path.join(d, ".vellichor-owner")).read() == "admin")
check("the owner can re-export over their own book", claim(d, "admin") is True)
check("another user is refused", claim(d, "bob") is False)
check("the refusal didn't rewrite the marker",
      open(os.path.join(d, ".vellichor-owner")).read() == "admin")

# a book exported before accounts existed has no marker
legacy = os.path.join(LIB, "Vellichor", "Legacy Book")
os.makedirs(legacy)
open(os.path.join(legacy, "book.m4b"), "w").close()
check("an unmarked pre-accounts folder is claimable", claim(legacy, "admin") is True)
check("and is marked from then on",
      open(os.path.join(legacy, ".vellichor-owner")).read() == "admin")
check("so a second user is now refused", claim(legacy, "bob") is False)

# distinct titles never collide
check("a different title is independent",
      claim(os.path.join(LIB, "Vellichor", "Another Tale"), "bob") is True)

shutil.rmtree(LIB, ignore_errors=True)
print("\nFAILED" if fails else "\nall export checks passed")
sys.exit(1 if fails else 0)
