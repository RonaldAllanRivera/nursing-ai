"""A small scikit-learn classifier that labels each gold phrase of a nurse's rough note as Data,
Action or Response, measured against Claude on the same phrases.

It shows what plain machine learning gets right and wrong on a few hundred words of nursing
shorthand, and whether the language model is worth its cost for that one job. Every run retrains
from the gold cases; nothing is saved to disk.
"""
