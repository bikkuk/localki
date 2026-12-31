"""DATEV export (5.7a).

Nothing in this package may import an LLM client. A Konto or a BU-Schluessel
that a model chose and a Konto she has booked forty times look identical in a
CSV, and only one of them is defensible to the Finanzamt years later.
``test_datev_no_model.py`` walks this package's AST to keep that true.
"""
