"""Remove corner-forming sheet-border lines from one finished Front View, in place."""
import sys
from PIL import Image
from deframe import deframe
p = sys.argv[1]; out, n = deframe(Image.open(p))
if n: out.save(p, quality=92)
