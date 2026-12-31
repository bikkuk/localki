"""Phase 5.5 — what the user has confirmed, counted.

Two things live here and they are deliberately kept apart (spec D7):

  * a **preference** — short German prose about how she wants to be answered,
    injected into the harness system prompt;
  * a **pattern** — an exact key mapped to an exact value, retrieved only on
    request, and returned with the count and the provenance behind it.

Three rules hold across the whole package:

  1. **Nothing here is a fact.** No badge, no rank, no promotion path. A
     pattern produces a *Vorschlag*, and because it registers nothing, 5.1's
     money lint already redacts any figure the model copies out of one.
  2. **Nothing is learned from the model.** ``SourceKind`` has three members —
     what she corrected, what she confirmed, what her own history contained —
     and no member for model output.
  3. **Retrieval is by exact normalised key.** No embeddings, no similarity,
     no fuzzy distance; see ``normalize`` for the measurement behind that.
"""

from app.learn.normalize import NORM_VERSION, normalize_key

__all__ = ["NORM_VERSION", "normalize_key"]
